"""The compose lifecycle manager's log lines never show a secret's value.

extract_service_environment_variables logs each service variable it collects,
each one it resolves, each Docker/system variable it keeps, and, at WARNING,
each one it cannot fully resolve. A variable whose key is sensitive shows a
placeholder in place of its value on all of these lines. A variable that took
a secret by substitution, directly or through another variable that did, in
the $NAME or the ${NAME} form, shows the placeholder on both sides of each of its
Resolved lines, and on its Preserving line and its WARNING line. Its Collected
line shows the value as written, which holds only the reference. In any other
value the user name and password of an address are hidden. Every line is still
emitted at its level, a variable that never took a secret still shows its value,
and the environment the manager returns keeps every raw value.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Tuple

import pytest

from panther.plugins.environments.network_environment.docker_compose.docker_compose_lifecycle_manager import (  # noqa: E501
    DockerComposeLifecycleManager,
)

SECRETS = [
    "hunter2-canary",
    "s3cr3t-canary",
    "tok-canary",
    "ghp-canary",
    "typed-canary",
]

# The service's environment, before the variables that take a secret by
# substitution. LD_LIBRARY_PATH is kept for Docker and takes no secret.
BASE_ENV = [
    ("DB_PASSWORD", "hunter2-canary"),
    ("SECRET_KEY", "s3cr3t-canary-$SOURCE_DIR"),
    ("API_TOKEN", "tok-canary$UNSET_VAR"),
    ("GITHUB_TOKEN", "$PATH:ghp-canary"),
    ("RUST_LOG", "rlog-value"),
    ("FOO_DIR", "$UNSET_VAR/x"),
    ("HOME_DIR", "$SOURCE_DIR/h"),
    ("LD_LIBRARY_PATH", "$LD_LIBRARY_PATH:/x"),
    ("TYPED_URL", "pg://admin:typed-canary@$SOURCE_DIR"),
    ("TYPED_COPY", "$TYPED_URL/x"),
]

# DB_URL, DSN and DSN_BRACED take DB_PASSWORD's value; X and X_BRACED take
# DB_URL's once DB_URL is resolved. The _BRACED variables refer to their source
# in the ${NAME} form only. Both orders are tried: a dependent listed before
# DB_URL resolves on a later pass.
DERIVED_ORDERS = [
    (
        "dependency_first",
        [
            ("DB_URL", "pg://u:$DB_PASSWORD@h"),
            ("DSN", "pg://$DB_PASSWORD@$UNSET_VAR"),
            ("DSN_BRACED", "pg://${DB_PASSWORD}@$UNSET_VAR"),
            ("X", "$DB_URL/x"),
            ("X_BRACED", "${DB_URL}/x"),
        ],
    ),
    (
        "dependent_first",
        [
            ("X_BRACED", "${DB_URL}/x"),
            ("X", "$DB_URL/x"),
            ("DSN_BRACED", "pg://${DB_PASSWORD}@$UNSET_VAR"),
            ("DSN", "pg://$DB_PASSWORD@$UNSET_VAR"),
            ("DB_URL", "pg://u:$DB_PASSWORD@h"),
        ],
    ),
]

# LATE_DSN takes DB_PASSWORD on the first pass and DB_HOST, listed after it,
# on the second, so its second Resolved line starts from a value that already
# holds the secret. LIB_SEARCH takes the secret and ends up kept for Docker
# behind a $PATH: prefix once EMPTY_PREFIX is substituted.
LATER_PASSES = [
    ("LATE_DSN", "pg://$DB_PASSWORD@$DB_HOST"),
    ("DB_HOST", "$SOURCE_DIR/h"),
    ("EMPTY_PREFIX", ""),
    ("LIB_SEARCH", "$EMPTY_PREFIX$PATH:$DB_PASSWORD"),
]

# JOINED resolves HOME_DIR on the first pass, before it holds a secret, and
# takes the secret through LATE_PART, a variable that took it, on the second,
# once MID_DIR, listed after both, is resolved. Both of its lines are hidden. No
# key rule marks these three names sensitive.
SPLIT_PASSES = [
    ("JOINED", "$HOME_DIR|$LATE_PART"),
    ("LATE_PART", "$DB_PASSWORD@$MID_DIR"),
    ("MID_DIR", "$SOURCE_DIR/m"),
    # LATE_PART is the start of this name, and its value is put in there too
    ("LONGER", "$LATE_PARTS/y"),
]


class RecordingHandler(logging.Handler):
    """Keep each record's level name and message."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: List[Tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.levelname, record.getMessage()))


@pytest.fixture(params=DERIVED_ORDERS, ids=[name for name, _ in DERIVED_ORDERS])
def extraction(request):
    """Run the extraction on one service; give its log lines and its result."""
    _, derived = request.param
    logger = logging.getLogger(
        f"test_compose_lifecycle_log_masks_secret_values.{request.node.name}"
    )
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = RecordingHandler()
    logger.addHandler(handler)
    try:
        manager = DockerComposeLifecycleManager(
            services_managers=[
                SimpleNamespace(
                    service_name="iut",
                    environments=dict(BASE_ENV + derived + LATER_PASSES + SPLIT_PASSES),
                )
            ],
            network_name="panther-test",
            config_file_path=Path("docker-compose.yml"),
            output_dir=Path("outputs"),
            timeout=1,
            logger=logger,
        )
        result = manager.extract_service_environment_variables()
    finally:
        logger.removeHandler(handler)
    return handler.lines, result


def _lines_starting(lines: List[Tuple[str, str]], level: str, prefix: str) -> List[str]:
    return [msg for lvl, msg in lines if lvl == level and msg.startswith(prefix)]


def test_no_log_line_shows_a_secret_value(extraction):
    lines, _ = extraction
    leaks = [
        (level, message)
        for level, message in lines
        for secret in SECRETS
        if secret in message
    ]
    assert leaks == []


@pytest.mark.parametrize(
    "level, prefix",
    [
        ("DEBUG", "Collected env var DB_PASSWORD="),
        ("DEBUG", "Resolved SECRET_KEY:"),
        ("DEBUG", "Preserving Docker/system variable GITHUB_TOKEN="),
        ("WARNING", "Could not fully resolve environment variable API_TOKEN="),
        ("DEBUG", "Resolved DB_URL:"),
        ("WARNING", "Could not fully resolve environment variable DSN="),
        ("DEBUG", "Resolved X:"),
        ("WARNING", "Could not fully resolve environment variable DSN_BRACED="),
        ("DEBUG", "Resolved X_BRACED:"),
        ("DEBUG", "Preserving Docker/system variable LIB_SEARCH="),
    ],
)
def test_masked_lines_are_still_emitted_at_their_levels(extraction, level, prefix):
    lines, _ = extraction
    assert len(_lines_starting(lines, level, prefix)) == 1


def test_a_variable_resolved_on_two_passes_logs_both_resolved_lines(extraction):
    lines, _ = extraction
    assert len(_lines_starting(lines, "DEBUG", "Resolved LATE_DSN:")) == 2


@pytest.mark.parametrize(
    "level, message",
    [
        ("DEBUG", "Collected env var RUST_LOG=rlog-value from service iut"),
        ("DEBUG", "Resolved HOME_DIR: $SOURCE_DIR/h -> /opt/h"),
        (
            "WARNING",
            "Could not fully resolve environment variable FOO_DIR=$UNSET_VAR/x",
        ),
        (
            "DEBUG",
            "Preserving Docker/system variable LD_LIBRARY_PATH=$LD_LIBRARY_PATH:/x",
        ),
    ],
)
def test_a_value_that_took_no_secret_stays_readable(extraction, level, message):
    lines, _ = extraction
    assert (level, message) in lines


def test_a_derived_variables_collected_line_shows_the_reference_as_written(
    extraction,
):
    # X takes the secret later, by substitution; its Collected line comes first
    # and holds only the reference. In an address a reference is hidden too.
    lines, _ = extraction
    assert ("DEBUG", "Collected env var X=$DB_URL/x from service iut") in lines
    assert (
        "DEBUG",
        "Collected env var DSN=pg://<REDACTED>@$UNSET_VAR from service iut",
    ) in lines


def test_an_address_shows_its_host_and_hides_a_password_typed_in_it(extraction):
    lines, _ = extraction
    resolved = "pg://<REDACTED>@/opt"
    assert (
        "DEBUG",
        f"Resolved TYPED_URL: pg://<REDACTED>@$SOURCE_DIR -> {resolved}",
    ) in lines
    assert ("DEBUG", f"Resolved TYPED_COPY: $TYPED_URL/x -> {resolved}/x") in lines


@pytest.mark.parametrize(
    "name, as_written, source",
    [
        ("DB_URL", "pg://u:$DB_PASSWORD@h", "DB_PASSWORD"),
        ("DSN", "pg://$DB_PASSWORD@$UNSET_VAR", "DB_PASSWORD"),
        ("DSN_BRACED", "pg://${DB_PASSWORD}@$UNSET_VAR", "DB_PASSWORD"),
        ("X", "$DB_URL/x", "DB_URL"),
        ("X_BRACED", "${DB_URL}/x", "DB_URL"),
    ],
    ids=["direct", "direct-unresolved", "direct-braced", "derived", "derived-braced"],
)
def test_the_resolved_line_that_takes_the_secret_hides_both_sides(
    extraction, name, as_written, source
):
    # Each of these takes the secret on its only Resolved line, so that line's
    # left side, the value as written, is hidden as well as its right side: it
    # shows neither that value nor the name of the variable it took the
    # secret from.
    lines, _ = extraction
    [resolved] = _lines_starting(lines, "DEBUG", f"Resolved {name}:")
    left = resolved[len(f"Resolved {name}: ") :].split(" -> ")[0]
    assert as_written not in resolved
    assert source not in left


def test_each_resolved_line_of_a_variable_that_takes_the_secret_is_hidden(
    extraction,
):
    lines, _ = extraction
    resolved = _lines_starting(lines, "DEBUG", "Resolved JOINED:")
    assert resolved == ["Resolved JOINED: <masked> -> <masked>"] * 2


def test_the_returned_environment_keeps_the_raw_values(extraction):
    _, result = extraction
    expected: Dict[str, str] = {
        "DB_PASSWORD": "hunter2-canary",
        "SECRET_KEY": "s3cr3t-canary-/opt",
        "API_TOKEN": "tok-canary$UNSET_VAR",
        "GITHUB_TOKEN": "$PATH:ghp-canary",
        "DB_URL": "pg://u:hunter2-canary@h",
        "DSN": "pg://hunter2-canary@$UNSET_VAR",
        "DSN_BRACED": "pg://hunter2-canary@$UNSET_VAR",
        "X": "pg://u:hunter2-canary@h/x",
        "X_BRACED": "pg://u:hunter2-canary@h/x",
        "LATE_DSN": "pg://hunter2-canary@/opt/h",
        "LIB_SEARCH": "$PATH:hunter2-canary",
        "LD_LIBRARY_PATH": "$LD_LIBRARY_PATH:/x",
        "TYPED_COPY": "pg://admin:typed-canary@/opt/x",
    }
    assert {key: result[key] for key in expected} == expected
