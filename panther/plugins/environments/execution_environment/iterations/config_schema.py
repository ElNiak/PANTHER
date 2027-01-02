"""Iterations execution environment configuration schema."""

from typing import Any

from pydantic import Field, field_validator

from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.environment import ExecutionEnvironmentConfig


class IterationsConfig(ExecutionEnvironmentConfig):
    """Configuration of the script that repeats a service's command.

    The command runs several times in the service's one container, within one
    run of the test, and a summary of the iterations can be written. The
    ``iterations`` line of a test is another setting: it replays the whole
    test, each time with new services and a result of its own.

    Each iteration runs the service's command again, word for word, with one
    exception: for an Ivy tester's QUIC test, each seed=<number> word of the
    command counts up by one per iteration, from the number that is set or that
    PANTHER picked. The iteration log shows the command of each iteration, seed
    included. To repeat one seed, use separate runs. A replayed test counts up
    from a seed that is set as well, by one per replay, so with both settings
    most numbers of a QUIC test come back: iteration 1 of replay 2 gets the
    number of iteration 2 of replay 1, and 10 replays of 10 iterations use only
    19 different seeds. Leave the seed unset to get different ones. The
    iterations of a MiniP or BGP test all repeat the seed of their replay: 10
    replays of 10 iterations use 10 seeds, and with the seed unset each replay
    gets one new seed.

    Like the other execution environments (Memcheck, Helgrind, GDB, strace,
    GPerf), this environment wraps the service, here with a script that runs
    the service's command *iterations* times. A service has one wrapper, so
    when another wrapping environment is set up on the same service, only the
    last one written runs (the service's setup log warns when a wrapper is
    replaced).

    The service's run timeout bounds all iterations together: it is one budget
    for the whole script, not one per iteration, so set it to cover every
    iteration and the delays between them. With ``parallel`` false, a service
    that never exits on its own, such as a server, runs only its first
    iteration: the run timeout ends it, and its summary reads runs: 0. With
    ``parallel`` set, the iterations run at once, so the run timeout must
    cover the longest iteration rather than their sum. Every copy of a service
    that neither exits on its own nor collides with its other copies starts
    at once and runs until the run timeout ends them all: its summary reads
    started: N (the number of iterations) and runs: 0. The copies of a server
    collide on its port: one copy usually keeps the port, and each of the
    others usually exits at once because it cannot bind it, counting as a
    failed run.

    Use cases:
        - Repeated connections: start a client N times against one server.
        - Statistical profiling: collect enough data points for meaningful
          performance metrics.

    Inherited fields from ``ExecutionEnvironmentConfig``:
        - ``enabled``: false leaves this entry out of its test at load (default: True).

    Example YAML::

        execution_environment:
          - type: iterations
            iterations: 10
            parallel: false
            aggregate_results: true
            delay_between_iterations: 2
    """

    # Plugin type identifier -- do not change.
    type: str = Field(default="iterations", description="Execution environment type")

    # -- Iteration control --

    iterations: int = Field(
        default=1,
        ge=1,
        description=(
            "Number of times each service's command runs inside its "
            "container. Must be >= 1. "
            "For an Ivy tester's QUIC test, each seed=<number> word of the "
            "command counts up by one per iteration. "
            "Default: 1 (single run, no repetition). To replay the whole test "
            "instead, set the test's own iterations."
        ),
    )
    parallel: bool = Field(
        default=False,
        description=(
            "Run iterations in parallel rather than sequentially. When "
            "True, the wrapper starts every iteration at once and waits "
            "for all of them, and delay_between_iterations is ignored. "
            "The run timeout then must cover the longest iteration rather "
            "than their sum. The iterations of one service share its ports "
            "and output files, so a server-role service's iterations "
            "collide on its port, and setup logs a warning for each such "
            "service. The run exits with the status of the highest-numbered "
            "failing iteration. The wrapper passes a TERM on once, to every "
            "iteration still running and to its service, and exits 143: a "
            "service that is still starting can miss it and keep running, and "
            "at the run timeout each service also gets the TERM that timeout "
            "sends to its whole process group. Each service starts with empty "
            "standard input, as it does without parallel, and with Ctrl-C "
            "(SIGINT) ignored. With aggregate_results, the wrapper rewrites the "
            "summary at its start, once every iteration has started, and "
            "after it has waited for each iteration, in iteration order. "
            "Default: False."
        ),
    )

    # -- Result handling --

    aggregate_results: bool = Field(
        default=True,
        description=(
            "At the script's start, as each iteration starts and completes "
            "(with parallel, once every iteration has started and after the "
            "script has waited for each, in iteration order), and again "
            "after the run, write a summary of the iterations from the "
            "iteration log into a registered output file: the number of "
            "runs, how many exited non-zero, and the minimum, mean and "
            "maximum duration (only when at least one iteration "
            "completed), then the configured number of iterations "
            "('configured'), how many ran the service ('started'), and "
            "'cut_short: 1' when the run ended while an iteration was "
            "running. A container killed before its post-run step, as "
            "Docker Compose's teardown does, keeps the summary as of the "
            "script's last rewrite. A restarted container's "
            "log is counted from the last 'Starting iterations wrapper' "
            "header it holds when the summary is written, followed by an "
            "'attempts' line when the log holds more than one header. When "
            "False, or when iterations is 1 (no wrapper runs), no "
            "summary is written. Default: True."
        ),
    )

    # -- Timing --

    delay_between_iterations: int = Field(
        default=0,
        ge=0,
        description=(
            "Delay in seconds between consecutive iterations. Use to "
            "allow resource cleanup or avoid rate limiting between "
            "runs. Must be >= 0. Only applies when parallel is False. "
            "Default: 0 (no delay)."
        ),
    )

    # Universal validators for flexible type conversion
    @field_validator("iterations", mode="before")
    @classmethod
    def validate_iterations(cls, v: Any) -> int:
        """Convert string/float to integer for iterations; refuse one below 1.

        Args:
            v: The configured value: an integer, or a numeric string or float.

        Returns:
            int: The value as an integer of 1 or more.

        Raises:
            ValueError: If the value is not a whole number (see
                validate_integer_field) or is below 1.
        """
        count = validate_integer_field(v, "iterations")
        if count < 1:
            raise ValueError(
                "iterations of the iterations environment must be 1 or more, "
                f"not {v!r}"
            )
        return count

    @field_validator("delay_between_iterations", mode="before")
    @classmethod
    def validate_delay(cls, v: Any) -> int:
        """Convert string/float to integer for delay; refuse one below 0.

        Args:
            v: The configured value: an integer, or a numeric string or float.

        Returns:
            int: The value as an integer of 0 or more.

        Raises:
            ValueError: If the value is not a whole number (see
                validate_integer_field) or is below 0.
        """
        delay = validate_integer_field(v, "delay_between_iterations")
        if delay < 0:
            raise ValueError(
                "delay_between_iterations of the iterations environment must be "
                f"0 or more seconds, not {v!r}"
            )
        return delay
