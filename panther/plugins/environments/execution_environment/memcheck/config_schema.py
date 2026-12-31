"""Memcheck memory error detector configuration schema."""

from typing import List, Optional

from pydantic import Field, field_validator

from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.environment import (
    ExecutionEnvironmentConfig,
    base_output_format_counts_as_unset,
)


class MemcheckConfig(ExecutionEnvironmentConfig):
    """Valgrind Memcheck configuration for memory error detection.

    Memcheck detects memory management errors in C/C++ programs: uninitialized
    reads, use-after-free, memory leaks, invalid heap operations, and mismatched
    allocation/deallocation calls. Use when debugging native services (e.g.,
    Picoquic, LSQUIC) for memory safety issues.

    The service runs under Valgrind within its run timeout (60 s by default),
    typically many times slower than natively: raise the service's timeout for
    a Valgrind run.

    Related execution environments:
        - Helgrind: Thread safety and data race detection (also Valgrind-based).
        - GPerf Heap: Heap profiling for allocation patterns and memory usage
          (lighter weight, no error detection).
        - GDB: Crash debugging with stack traces (complementary to Memcheck).

    Inherited fields from ``ExecutionEnvironmentConfig``:
        - ``enabled``: false leaves this entry out of its test at load (default: True).

    Example YAML::

        execution_environment:
          - type: memcheck
            leak_check: full
            track_origins: true
            show_leak_kinds: definite,possible,indirect
            output_format: xml
            suppression_file: /path/to/suppressions.supp
    """

    # Plugin type identifier -- do not change.
    type: str = Field(default="memcheck", description="Execution environment type")

    # -- Leak detection options --

    leak_check: str = Field(
        default="summary",
        description=(
            "Search for memory leaks when the client program finishes. "
            "Options: 'no', 'summary', 'yes', 'full'. "
            "'summary' gives a count per leak kind; 'full' lists each "
            "individual leak in detail. With output_format 'xml' Valgrind "
            "always does the full leak check, so leak_check: 'no' then has "
            "no effect, and the Memcheck summary says so. The blocks that "
            "a service still holds when docker_compose stops it at the end "
            "of the test, as it normally does a server, are counted as "
            "still reachable; a few may show as possibly or definitely "
            "lost."
        ),
    )
    leak_resolution: str = Field(
        default="high",
        description=(
            "How strictly Memcheck merges multiple leaks into a single "
            "report based on call-stack similarity. Options: 'low' "
            "(aggressive merging), 'med', 'high' (least merging, most "
            "detail)."
        ),
    )
    show_leak_kinds: str = Field(
        default="definite,possible",
        description=(
            "Comma-separated leak kinds to display in a full leak "
            "search. Values: 'definite', 'indirect', 'possible', "
            "'reachable', 'all', 'none'. Example: "
            "'definite,indirect,possible'."
        ),
    )
    errors_for_leak_kinds: str = Field(
        default="definite,possible",
        description=(
            "Comma-separated leak kinds to count as errors (affecting "
            "the exit code). Same values as show_leak_kinds."
        ),
    )
    leak_check_heuristics: str = Field(
        default="all",
        description=(
            "Comma-separated heuristics for identifying interior "
            "pointers to heap blocks. Values: 'stdstring', 'length64', "
            "'newarray', 'multipleinheritance', 'all', 'none'."
        ),
    )
    show_reachable: Optional[str] = Field(
        default=None,
        description=(
            "Alternative way to control display of reachable blocks. "
            "Values: 'yes', 'no'. When set, overrides show_leak_kinds "
            "for the 'reachable' category. Default: None (not set)."
        ),
    )
    show_possibly_lost: Optional[str] = Field(
        default=None,
        description=(
            "Alternative way to control display of possibly-lost "
            "blocks. Values: 'yes', 'no'. When set, overrides "
            "show_leak_kinds for the 'possible' category. "
            "Default: None (not set)."
        ),
    )
    xtree_leak: bool = Field(
        default=False,
        description=(
            "Output leak search results as a Callgrind-format "
            "execution tree file, viewable in KCachegrind."
        ),
    )
    xtree_leak_file: str = Field(
        default="xtleak.kcg.%p",
        description=(
            "Filename for the xtree leak report. The '%p' placeholder "
            "is replaced with the process PID. "
            "Default: 'xtleak.kcg.%p'."
        ),
    )

    # -- Undefined value detection options --

    undef_value_errors: bool = Field(
        default=True,
        description=(
            "Report uses of undefined (uninitialized) value errors. "
            "Disable to reduce noise when only leak checking is needed."
        ),
    )
    track_origins: bool = Field(
        default=False,
        description=(
            "Track the origin of uninitialized values back to their "
            "point of creation. Increases memory overhead (~100MB) and "
            "slows execution (~1.5x), but produces more actionable "
            "error reports."
        ),
    )
    partial_loads_ok: bool = Field(
        default=True,
        description=(
            "Allow partial loads from addresses where some bytes are "
            "addressable and others are not. Set to False for stricter "
            "checking."
        ),
    )
    expensive_definedness_checks: str = Field(
        default="auto",
        description=(
            "Use more precise but expensive instrumentation for "
            "bit-level definedness tracking. Options: 'no' (fastest), "
            "'auto' (Valgrind decides), 'yes' (most precise)."
        ),
    )

    # -- Stack trace and free-list options --

    keep_stacktraces: str = Field(
        default="alloc-and-free",
        description=(
            "Which stack traces to keep for malloc'd/free'd blocks. "
            "Options: 'alloc', 'free', 'alloc-and-free' (both), "
            "'alloc-then-free' (alloc until free), 'none'. More traces "
            "use more memory but give better error context."
        ),
    )
    freelist_vol: int = Field(
        default=20000000,
        description=(
            "Maximum total size in bytes of blocks in the free queue. "
            "Larger values delay actual deallocation, increasing the "
            "chance of detecting dangling-pointer accesses. "
            "Default: 20000000 (~20 MB)."
        ),
    )
    freelist_big_blocks: int = Field(
        default=1000000,
        description=(
            "Size threshold in bytes above which freed blocks are "
            "prioritized for retention in the free queue. "
            "Default: 1000000 (~1 MB)."
        ),
    )

    # -- Compatibility and edge-case options --

    workaround_gcc296_bugs: bool = Field(
        default=False,
        description=(
            "Assume some reads/writes below the stack pointer are due "
            "to GCC 2.96 bugs rather than real errors. Only needed for "
            "very old compiled code."
        ),
    )
    ignore_range_below_sp: Optional[str] = Field(
        default=None,
        description=(
            "Range of offsets below the stack pointer to ignore, as "
            "'<size>-<delta>'. Example: '8192-8189'. "
            "Default: None (not set)."
        ),
    )
    show_mismatched_frees: bool = Field(
        default=True,
        description=(
            "Report when heap blocks are deallocated with a function "
            "that does not match the allocator (e.g., malloc/delete "
            "mismatch)."
        ),
    )
    show_realloc_size_zero: bool = Field(
        default=True,
        description=(
            "Report calls to realloc() with size zero, which is "
            "implementation-defined behavior."
        ),
    )
    ignore_ranges: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated address ranges to exclude from checking. "
            "Format: '0xPP-0xQQ,0xRR-0xSS'. "
            "Default: None (not set)."
        ),
    )
    malloc_fill: Optional[str] = Field(
        default=None,
        description=(
            "Fill newly malloc'd blocks with this byte value (hex, "
            "e.g. '0xAA'). Useful for detecting use of uninitialized "
            "heap memory. Default: None (not set)."
        ),
    )
    free_fill: Optional[str] = Field(
        default=None,
        description=(
            "Fill freed blocks with this byte value (hex, e.g. "
            "'0xBB'). Useful for detecting use-after-free. "
            "Default: None (not set)."
        ),
    )

    # -- Output configuration --

    output_format: str = Field(
        default="xml",
        description=(
            "Output format for Memcheck reports. Options: 'text' "
            "(human-readable), 'xml' (machine-parseable). "
            "Default: 'xml'. With 'xml' Valgrind writes one file for "
            "each process of the program, '<log>.<process number>.xml', and "
            "the summary reads them all. It names a process that did not "
            "finish, or that another program replaced, as in a system() "
            "call, and does not call such a run clean. Valgrind ends a "
            "process that a fork makes when it cannot create this file, for "
            "example after the program has given up the right to write in "
            "/app/logs. The summary then names that process, and does not "
            "call the run clean either."
        ),
    )
    generate_suppressions: bool = Field(
        default=False,
        description=(
            "Generate suppression entries for each detected error. "
            "Useful for building a suppression file to filter known "
            "issues in subsequent runs."
        ),
    )
    suppression_file: Optional[str] = Field(
        default=None,
        description=(
            "Path to a Valgrind suppression file (.supp) to ignore "
            "known issues. Can be absolute or relative to the working "
            "directory. Shared concept with Helgrind, but suppression "
            "entries are tool-specific. Default: None (not set)."
        ),
    )
    xml_user_comment: Optional[str] = Field(
        default=None,
        description=(
            "Arbitrary user comment embedded in XML output, on one line: "
            "one newline at its end (as a YAML block scalar such as '|' "
            "leaves) is dropped, and a comment that holds any other newline "
            "is refused. Useful for "
            "tagging runs with test identifiers or build versions. "
            "Default: None (not set)."
        ),
    )

    # -- Additional CLI parameters --

    additional_parameters: List[str] = Field(
        default_factory=list,
        description=(
            "Additional command-line parameters passed verbatim to "
            "'valgrind --tool=memcheck'. Example: "
            "['--vgdb=yes', '--vgdb-error=0']."
        ),
    )

    # Universal validators for flexible type conversion
    @field_validator("freelist_vol", mode="before")
    @classmethod
    def validate_freelist_vol(cls, v):
        """Convert string/float to integer for freelist volume."""
        return validate_integer_field(v, "freelist_vol")

    @field_validator("freelist_big_blocks", mode="before")
    @classmethod
    def validate_freelist_big_blocks(cls, v):
        """Convert string/float to integer for freelist big blocks."""
        return validate_integer_field(v, "freelist_big_blocks")

    @field_validator("output_format", mode="before")
    @classmethod
    def saved_output_format(cls, v):
        """Count the old saved default as not set."""
        return base_output_format_counts_as_unset(cls, v)

    @field_validator("xml_user_comment")
    @classmethod
    def validate_xml_user_comment(cls, v: Optional[str]) -> Optional[str]:
        r"""Drop one final line ending and refuse a comment that spans lines.

        Valgrind writes the comment into its XML report unescaped. The
        memcheck summary steps leave it out line by line, which is exact for a
        comment of one line, whatever it holds. A one-line comment written as
        a YAML block scalar ('|' or '>') loads with one newline at its end,
        which is dropped. A final '\r\n', which only an escape in a
        double-quoted scalar can write, is one line ending and is dropped
        whole; a final '\r' with no newline after it is kept.

        Args:
            v: The comment, or None when it is not set

        Returns:
            Optional[str]: The comment, without one final line ending

        Raises:
            ValueError: When the comment holds a newline other than one final
                line ending
        """
        if v is not None and v.endswith("\r\n"):
            v = v[:-2]
        elif v is not None and v.endswith("\n"):
            v = v[:-1]
        if v is not None and "\n" in v:
            raise ValueError("xml_user_comment must be one line: it holds a newline")
        return v
