"""The compose environment reads a run timeout the way GNU ``timeout`` reads it.

``read_run_timeout`` gives each spelling ``timeout`` accepts the duration
``timeout`` reads: decimal, hex or ``inf``, with an ``s``, ``m``, ``h`` or ``d``
suffix. A duration of 0 sets no time limit, and every spelling ``timeout``
refuses with status 125 reads as refused. One test runs the real GNU
``timeout`` where the machine has it, each spelling handed over through
``bash -c`` as the entrypoint hands it, one shell-quoted word, and checks that
it refuses exactly the spellings the reader calls refused, sets no limit for
those read as disabled or never, and ends a short sleep only for an armed
duration shorter than that sleep.
"""

import os
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.plugins.environments.network_environment.docker_compose.run_timeout import (  # noqa: E501
    read_run_timeout,
)

# Each spelling, the state the reader gives it, and its threshold in ms.
READINGS = [
    ("0x10", "armed", 16_000),
    ("0x0.8", "armed", 500),
    ("0x1p1s", "armed", 2_000),
    ("0x1d", "armed", 29_000),
    ("0x1p1d", "armed", 172_800_000),
    ("0X10", "armed", 16_000),
    ("inf", "never", None),
    ("INF", "never", None),
    ("infinity", "never", None),
    # Case folds in ASCII only: dotless i and dotted capital I are no i.
    ("ınf", "refused", None),
    ("İnf", "refused", None),
    ("ınfınıty", "refused", None),
    ("1e400", "never", None),
    ("0x1p9999", "never", None),
    ("+5", "armed", 5_000),
    ("5.", "armed", 5_000),
    (".5", "armed", 500),
    ("1E1s", "armed", 10_000),
    ("30s", "armed", 30_000),
    ("1m", "armed", 60_000),
    ("1h", "armed", 3_600_000),
    ("1d", "armed", 86_400_000),
    ("1e9", "armed", 1_000_000_000_000),
    (" 60 ", "armed", 60_000),
    ("\t60\t", "armed", 60_000),
    # The reader removes only the spaces and tabs around the value; strtod
    # skips a vertical tab, form feed, carriage return or newline in front of
    # the number, with any space or tab after it, but none after the number,
    # and no other blank anywhere.
    ("\v60", "armed", 60_000),
    ("60\v", "refused", None),
    ("\f60", "armed", 60_000),
    ("60\f", "refused", None),
    ("\r60", "armed", 60_000),
    ("60\r", "refused", None),
    ("\u00a060", "refused", None),
    ("60\u00a0", "refused", None),
    ("\u168060", "refused", None),
    ("60\u1680", "refused", None),
    ("\x1c60", "refused", None),
    ("60\x1c", "refused", None),
    ("60\n", "refused", None),
    ("\n60", "armed", 60_000),
    ("\n 60", "armed", 60_000),
    ("60\t\v", "refused", None),
    # Quoted, the value is one word: blanks inside it split nothing off, so
    # timeout reads an option as part of that word and finds no duration.
    ("5 60", "refused", None),
    ("60 s", "refused", None),
    ("-k 5 60", "refused", None),
    ("--kill-after=5 60", "refused", None),
    ("-s KILL 60", "refused", None),
    ("-v 60", "refused", None),
    ("--foreground 60", "refused", None),
    ('5"; echo "', "refused", None),
    ("$(echo 5)", "refused", None),
    ("  ", "refused", None),
    (60, "armed", 60_000),
    (2.5, "armed", 2_500),
    ("0", "disabled", None),
    ("0s", "disabled", None),
    ("0.0", "disabled", None),
    ("0x0", "disabled", None),
    # Behind a blank strtod skips, a leading - is a sign and no option.
    ("\v-0", "disabled", None),
    ("\v-0.0", "disabled", None),
    ("\v-0x0", "disabled", None),
    ("\n-0s", "disabled", None),
    ("\v-1", "refused", None),
    ("\v-0x1", "refused", None),
    ("\v-inf", "refused", None),
    ("\v-0x1p9999", "refused", None),
    ("1e-400", "disabled", None),
    ("0x1p-9999", "disabled", None),
    ("\v-1e-400", "disabled", None),
    ("\v-0x1p-9999", "disabled", None),
    ("0.0005", "armed", 0),
    ("1_000", "refused", None),
    ("nan", "refused", None),
    ("-1", "refused", None),
    ("-0", "refused", None),
    ("0x", "refused", None),
    ("5ms", "refused", None),
    ("5S", "refused", None),
    ("1e", "refused", None),
    ("٥", "refused", None),
    ("soon", "refused", None),
]


@pytest.mark.parametrize(
    "value, state, threshold_ms", READINGS, ids=[repr(row[0]) for row in READINGS]
)
def test_each_spelling_reads_as_timeout_reads_it(value, state, threshold_ms):
    reading = read_run_timeout(value)

    assert reading.text == str(value).strip(" \t")
    assert reading.state == state
    assert reading.threshold_ms == threshold_ms


@pytest.mark.parametrize(
    "value, word",
    [
        (60, "60"),
        (2.5, "2.5"),
        (" 60 ", "60"),
        ("1m", "1m"),
        ("+5", "+5"),
        ("-k 5 60", "'-k 5 60'"),
        ("60\n", "'60\n'"),
        ("$(echo 5)", "'$(echo 5)'"),
        ("  ", "''"),
    ],
)
def test_the_value_is_one_shell_word(value, word):
    """A plain value stays bare, and any other is quoted, so none is split or run."""
    reading = read_run_timeout(value)

    assert reading.shell_word == word
    assert shlex.split(reading.shell_word) == [reading.text]


@pytest.mark.parametrize(
    "value, full_text, short_text",
    [
        (60, "60 seconds", "60 s"),
        (2.5, "2.5 seconds", "2.5 s"),
        ("inf", "inf seconds", "inf s"),
        ("1m", "1m (60 s)", "1m = 60 s"),
        ("30s", "30s (30 s)", "30s = 30 s"),
        ("0x10", "0x10 (16 s)", "0x10 = 16 s"),
        ("0x0.8", "0x0.8 (0.5 s)", "0x0.8 = 0.5 s"),
        # One unit in the last place above 1 s is not printed as 1 s.
        (
            "0x1.0000000000001p0",
            "0x1.0000000000001p0 (1.0000000000000002 s)",
            "0x1.0000000000001p0 = 1.0000000000000002 s",
        ),
        # A zero behind a sign is printed with no sign of its own.
        ("\v-0s", "\v-0s (0 s)", "\v-0s = 0 s"),
        ("soon", "soon seconds", "soon s"),
    ],
)
def test_a_value_that_is_not_in_seconds_is_named_with_its_seconds(
    value, full_text, short_text
):
    reading = read_run_timeout(value)

    assert reading.full_text == full_text
    assert reading.short_text == short_text


# Spellings past the largest double: strtod reads them as infinite and flags a
# range error. The coreutils timeout these rows were read with takes them as
# never ending; a timeout that rejects the range error refuses them.
OVERFLOWS = ("1e400", "0x1p9999")

# Spellings below the smallest double, which the reader reads as 0. GNU
# coreutils 8.30, which the service images hold, ended ``timeout 1e-400 true``
# with 0, as it ends ``timeout 0 true``; 9.12 takes such a value for a tiny
# duration and ends the command at once, and refuses a negative one.
UNDERFLOWS = ("1e-400", "0x1p-9999")
NEGATIVE_UNDERFLOWS = ("\v-1e-400", "\v-0x1p-9999")

# How long the command of a parity row sleeps, in milliseconds.
SLEEP_MS = 100


def timeout_status(timeout, value):
    """Return GNU timeout's status on ``value``, handed over as the entrypoint does.

    The entrypoint puts the reading's shell word into the command line that
    ``bash -c`` runs, so timeout receives the value as one argument. The C
    locale is the one an image that sets no locale runs in.

    Args:
        timeout: The path of GNU timeout.
        value: The run timeout, as the service's run command gives it.

    Returns:
        The status of ``timeout <value> sleep 0.1``: 125 for a value timeout
        refuses, 124 for a duration that ends the sleep, otherwise 0.
    """
    word = read_run_timeout(value).shell_word
    sleep = shlex.quote(shutil.which("sleep"))
    command = f"{shlex.quote(timeout)} {word} {sleep} {SLEEP_MS / 1000}"
    return subprocess.run(
        ["bash", "-c", command],
        capture_output=True,
        env={**os.environ, "LC_ALL": "C"},
        check=False,
    ).returncode


@pytest.fixture(scope="module")
def gnu_timeout():
    """Return GNU timeout's path, and how it reads a duration outside a double.

    ``other_underflows`` holds the underflow rows this timeout does not read as
    0, each with timeout's status; the first row of each sign decides for the
    rows of that sign.

    Skips the test where the machine has no GNU coreutils timeout on PATH.
    """
    timeout = shutil.which("timeout")
    version = (
        subprocess.run(
            [timeout, "--version"], capture_output=True, text=True, check=False
        ).stdout
        if timeout
        else ""
    )
    if "GNU coreutils" not in version:
        pytest.skip("this machine has no GNU coreutils timeout on PATH")
    return SimpleNamespace(
        path=timeout,
        reads_overflow=timeout_status(timeout, OVERFLOWS[0]) != 125,
        other_underflows={
            row: timeout_status(timeout, row)
            for rows in (UNDERFLOWS, NEGATIVE_UNDERFLOWS)
            if timeout_status(timeout, rows[0]) != 0
            for row in rows
        },
    )


@pytest.mark.parametrize(
    "value, state, threshold_ms", READINGS, ids=[repr(row[0]) for row in READINGS]
)
def test_timeout_does_what_the_reading_says(gnu_timeout, value, state, threshold_ms):
    """The real GNU timeout refuses, ends or leaves a short sleep as it is read.

    A row past or below what a double holds is skipped where this timeout reads
    such a number in another way than the reader. That skip proves nothing: it
    says that the two disagree there.
    """
    if str(value) in OVERFLOWS and not gnu_timeout.reads_overflow:
        pytest.skip(
            f"timeout {gnu_timeout.path} refuses a duration past the largest double"
        )
    if str(value) in gnu_timeout.other_underflows:
        pytest.skip(
            f"not proved: timeout {gnu_timeout.path} ends with "
            f"{gnu_timeout.other_underflows[str(value)]} for {value!r}, "
            "which the reader reads as 0"
        )

    if state == "refused":
        expected = 125
    elif state == "armed" and threshold_ms < SLEEP_MS:
        expected = 124
    else:
        expected = 0
    assert timeout_status(gnu_timeout.path, value) == expected
