"""Read a service's run timeout the way GNU ``timeout`` reads its duration.

The compose entrypoint runs the service command under ``timeout <value>``. When
the command ends with 124 or 137, the entrypoint tells the run timeout from an
earlier end by the command's run time. ``read_run_timeout`` reads the same value
at render time, so that the check compares the run time with the duration
``timeout`` itself reads.

The reader removes the spaces and tabs around the value, and the entrypoint
hands ``timeout`` what is left as one shell-quoted word, so the shell splits,
expands and runs no part of it. ``timeout`` reads its duration with C's
``strtod`` in the C locale, then at most one suffix: ``s`` (seconds, the
default), ``m``, ``h`` or ``d``. ``strtod`` skips the blanks in front of the
number (newline, vertical tab, form feed, carriage return, and a space or tab
after one of these), but no blank after it, and reads, behind an optional sign,
a decimal number with an optional point and exponent; a hexadecimal one
(``0x10``, ``0x0.8``, ``0x1p1``); or ``inf`` or ``infinity`` in any ASCII case.
``timeout`` refuses a duration below 0 and every other spelling (``1_000``,
``nan``, ``0x``, ``5ms``, ``5 60``): it exits 125 and does not run the command.

A value that starts with ``-`` never reaches that parse, since ``timeout`` takes
it for an option, and reads as refused: ``timeout`` finds no duration and exits
125, or prints its help or version and exits 0 for ``--help`` or ``--version``.
Neither runs the command. Behind a blank, the ``-`` is a sign.

A duration of 0 runs the command with no time limit. A number too small for a
double (``1e-400``) reads as 0, as the service images' coreutils 8.30 appears to
read it; coreutils 9.12 ends the command at once. Behind a blank, a negative
number that small reads as 0 too; 9.12 refuses it.
"""

import math
import re
import shlex
from dataclasses import dataclass
from typing import Literal, Optional

RunTimeoutState = Literal["armed", "disabled", "refused", "never"]

# The seconds in one unit of each suffix timeout reads.
SUFFIX_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# A threshold past this many milliseconds (about 146 million years) is never
# reached by a run, and it stays inside bash's 64-bit arithmetic.
NEVER_AFTER_MS = 2**62

# The blanks removed around the value before it is quoted as one shell word:
# timeout refuses a blank after the number, and bash removes these two around a
# value that is not quoted.
_SHELL_BLANKS = " \t"

# strtod's number in the C locale, after the blanks it skips, then one optional
# suffix. The value reaches timeout as one quoted word, so the blanks inside it
# are strtod's to skip or timeout's to refuse. Only ASCII digits and blanks
# count, and inf folds ASCII case only, as in the C locale. The number is tried
# whole before a last d is read as a suffix, as strtod reads the longest number
# it can: 0x1d is hex 29, not 0x1 days.
_DURATION = re.compile(
    r"\s*"
    r"(?P<sign>[+-]?)(?P<number>"
    r"(?P<hex>0[xX](?:[0-9a-fA-F]+\.?[0-9a-fA-F]*|\.[0-9a-fA-F]+)"
    r"(?:[pP][+-]?[0-9]+)?)"
    r"|(?P<infinite>(?i:infinity|inf))"
    r"|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
    r")(?P<suffix>[smhd])?",
    re.ASCII,
)


def _seconds_text(seconds: float) -> str:
    """Return the shortest text that reads back as exactly ``seconds``.

    Args:
        seconds: A duration in seconds.

    Returns:
        The float's ``repr`` with no ``.0`` after a whole number, such as
        ``"16"``, ``"0.5"`` or ``"1.0000000000000002"``.
    """
    text = repr(seconds)
    return text[:-2] if text.endswith(".0") else text


@dataclass(frozen=True)
class RunTimeoutReading:
    """A run timeout as ``timeout`` reads it.

    Attributes:
        text: The value as ``timeout`` receives it: the spaces and tabs
            around it removed, and every other character kept.
        state: ``"armed"`` for a duration that ends a run of that length;
            ``"disabled"`` for a duration of 0, which sets no time limit;
            ``"refused"`` for a value ``timeout`` refuses with status 125;
            ``"never"`` for ``inf`` or a duration past ``NEVER_AFTER_MS``.
        threshold_ms: For an armed run timeout, its duration in whole
            milliseconds, rounded down; None in every other state.
        seconds: The duration in seconds, suffix applied, 0.0 for a zero of
            either sign; None when refused.
        in_seconds: Whether ``text`` already reads as the duration in seconds:
            a decimal number or ``inf`` with no suffix.
    """

    text: str
    state: RunTimeoutState
    threshold_ms: Optional[int]
    seconds: Optional[float] = None
    in_seconds: bool = True

    @property
    def shell_word(self) -> str:
        """Return the value as the entrypoint writes it on ``timeout``'s command line.

        Returns:
            str: ``text`` as one shell word: bare when it holds no character the shell
            reads, such as ``60`` or ``1m``, and quoted otherwise, such as
            ``'-k 5 60'``.
        """
        return shlex.quote(self.text)

    @property
    def full_text(self) -> str:
        """Return the run timeout as a log line names it in full.

        Returns:
            ``"60 seconds"`` for a value that reads as seconds, or the value
            and its seconds, such as ``"1m (60 s)"`` or ``"0x10 (16 s)"``.
        """
        if self.seconds is None or self.in_seconds:
            return f"{self.text} seconds"
        return f"{self.text} ({_seconds_text(self.seconds)} s)"

    @property
    def short_text(self) -> str:
        """Return the run timeout as a log line names it in brackets.

        Returns:
            ``"60 s"`` for a value that reads as seconds, or the value and its
            seconds, such as ``"1m = 60 s"`` or ``"0x10 = 16 s"``.
        """
        if self.seconds is None or self.in_seconds:
            return f"{self.text} s"
        return f"{self.text} = {_seconds_text(self.seconds)} s"


def read_run_timeout(value: object) -> RunTimeoutReading:
    """Read a run timeout the way GNU ``timeout`` reads its duration.

    Args:
        value: The run timeout as the service's run command gives it, such as
            ``60``, ``2.5``, ``"1m"`` or ``"0x10"``. It is read as text with
            the spaces and tabs around it removed; ``timeout`` receives that
            text as one word.

    Returns:
        RunTimeoutReading: The reading: its state and, for an armed run timeout, the
        threshold in milliseconds.
    """
    text = str(value).strip(_SHELL_BLANKS)
    refused = RunTimeoutReading(text=text, state="refused", threshold_ms=None)
    match = _DURATION.fullmatch(text)
    # timeout takes a value that starts with - for an option.
    if match is None or text.startswith("-"):
        return refused
    number = match["number"]
    if match["infinite"]:
        seconds = math.inf
    elif match["hex"]:
        try:
            seconds = float.fromhex(number)
        except OverflowError:
            # strtod reads a number past the largest double as infinite.
            seconds = math.inf
    else:
        seconds = float(number)
    if match["sign"] == "-" and seconds != 0:
        return refused
    suffix = match["suffix"]
    in_seconds = not match["hex"] and suffix is None
    multiplier = SUFFIX_SECONDS[suffix or "s"]
    total = seconds * multiplier
    if seconds == 0:
        state: RunTimeoutState = "disabled"
        threshold_ms = None
    else:
        milliseconds = seconds * multiplier * 1000
        if milliseconds > NEVER_AFTER_MS:
            state = "never"
            threshold_ms = None
        else:
            state = "armed"
            threshold_ms = int(milliseconds)
    return RunTimeoutReading(
        text=text,
        state=state,
        threshold_ms=threshold_ms,
        seconds=total,
        in_seconds=in_seconds,
    )
