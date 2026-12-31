"""Google Performance Tools heap profiler configuration schema."""

from typing import List, Optional

from pydantic import Field, field_validator

from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.environment import ExecutionEnvironmentConfig


class GperfHeapConfig(ExecutionEnvironmentConfig):
    """Google Performance Tools (gperftools) heap profiling configuration.

    Uses ``libtcmalloc.so`` from gperftools to profile heap memory allocation
    patterns: where memory is allocated, how much is in use, and where leaks
    occur. Use when investigating memory growth, allocation hotspots, or
    comparing memory usage across protocol implementations.

    Note: This is gperftools (the Google performance library), not GNU gperf
    (the perfect hash function generator).

    GPerf Heap profiles *where memory is allocated*, while GPerf CPU profiles
    *where CPU time is spent*. They use different libraries (``libtcmalloc``
    vs. ``libprofiler``) and produce different output formats. For memory
    *error* detection (use-after-free, buffer overflows), use Valgrind
    Memcheck instead.

    Related execution environments:
        - GPerf CPU: CPU time profiling (also gperftools-based).
        - Memcheck: Memory error detection (Valgrind, slower but finds bugs).
        - GDB: Crash debugging with AddressSanitizer integration.

    Inherited fields from ``ExecutionEnvironmentConfig``:
        - ``enabled``: false leaves this entry out of its test at load (default: True).

    Example YAML::

        execution_environment:
          - type: gperf_heap
            heap_profile_allocation_interval: 524288
            heap_check_type: normal
            enable_leak_check: true
            generate_pdf: true
    """

    # Plugin type identifier -- do not change.
    type: str = Field(default="gperf_heap", description="Execution environment type")

    # -- Profiler library configuration --

    tcmalloc_library: Optional[str] = Field(
        default=None,
        description=(
            "Absolute path to the tcmalloc library preloaded into the "
            "service (LD_PRELOAD). When None, "
            "/usr/lib/x86_64-linux-gnu/libtcmalloc_and_profiler.so.4 is "
            "used. Default: None."
        ),
    )

    # -- Heap profiling options --

    heap_profile_allocation_interval: Optional[int] = Field(
        default=None,
        description=(
            "Number of bytes allocated between heap profile snapshots. "
            "Smaller values produce more snapshots (higher resolution) "
            "at the cost of increased overhead. When None, gperftools "
            "uses its built-in default of 524288 (512 KB). "
            "Default: None."
        ),
    )
    heap_profile_inuse_interval: Optional[int] = Field(
        default=None,
        description=(
            "Number of bytes of in-use memory change that triggers a "
            "new heap profile snapshot. Complements allocation_interval "
            "by tracking net memory usage rather than gross allocations. "
            "Default: None (not set, gperftools default applies)."
        ),
    )
    heap_profile_time_interval: Optional[int] = Field(
        default=10,
        description=(
            "Interval in seconds between automatic heap profile "
            "snapshots. gperftools checks the interval only while the "
            "program allocates, so an idle program writes no new one. "
            "The snapshots already written survive a service that is "
            "killed, but no analysis of them runs then. docker_compose "
            "first asks a service that still runs at the end of the "
            "test, as a server normally does, to stop: the analysis "
            "runs unless that takes more than 30 seconds. None or 0 "
            "turns time-based snapshots off. Default: 10."
        ),
    )
    heap_check_type: Optional[str] = Field(
        default=None,
        description=(
            "Type of heap checking to apply. Options: 'normal' "
            "(standard checks), 'strict' (stricter checking), "
            "'draconian' (most aggressive, may report more false "
            "positives). "
            "The leak checker runs beside the heap profiler, which still "
            "writes its dumps. A leak it finds, even one of a shell that "
            "launches the service, makes the service exit with status 1, "
            "which ends the run early, and the setup logs a WARNING for "
            "each service it wraps. The report goes to the service's "
            "stderr log and names the leaking functions: the wrapper sets "
            "PPROF_PATH=/usr/bin/google-pprof. With 'local', only the "
            "checks the program declares itself run, so a program that "
            "declares none reports nothing. The checker's own leak dumps "
            "stay in the container's /tmp and are not collected. A "
            "service that is killed never reaches the check at exit. "
            "docker_compose first sends SIGTERM to one that still runs at "
            "the end of the test: one that then exits normally reaches it. "
            "Default: None (HEAPCHECK then follows "
            "enable_leak_check: normal, or local without "
            "leak_check_at_exit)."
        ),
    )

    # -- Output configuration --

    generate_pdf: bool = Field(
        default=True,
        description=(
            "After the run, render the latest heap dump to a PDF "
            "allocation graph ('pprof_binary --pdf', given the program "
            "the dump names), registered as the service's "
            "heap_profile_pdf output. pprof draws it with graphviz. "
            "Default: True."
        ),
    )
    generate_text_report: bool = Field(
        default=False,
        description=(
            "After the run, write the whole 'pprof_binary --text --lines' "
            "report of the latest heap dump to a text file, registered "
            "as the service's heap_text_report output. The heap "
            "analysis keeps only the report's first 20 lines. "
            "Default: False."
        ),
    )

    # -- Memory leak detection --

    enable_leak_check: bool = Field(
        default=False,
        description=(
            "Enable tcmalloc-based memory leak checking. Lighter "
            "weight than Valgrind Memcheck but less detailed. Sets "
            "HEAPCHECK=normal unless heap_check_type is given, which "
            "wins. "
            "The leak checker runs beside the heap profiler, which still "
            "writes its dumps. A leak it finds, even one of a shell that "
            "launches the service, makes the service exit with status 1, "
            "which ends the run early, and the setup logs a WARNING for "
            "each service it wraps. The report goes to the service's "
            "stderr log and names the leaking functions: the wrapper sets "
            "PPROF_PATH=/usr/bin/google-pprof. With 'local', only the "
            "checks the program declares itself run, so a program that "
            "declares none reports nothing. The checker's own leak dumps "
            "stay in the container's /tmp and are not collected. A "
            "service that is killed never reaches the check at exit. "
            "docker_compose first sends SIGTERM to one that still runs at "
            "the end of the test: one that then exits normally reaches it. "
            "Default: False."
        ),
    )
    leak_check_at_exit: bool = Field(
        default=True,
        description=(
            "Perform a leak check when the profiled program exits. "
            "Only effective when enable_leak_check is True: False sets "
            "HEAPCHECK=local (only explicit checker scopes are checked) "
            "unless heap_check_type is given. Default: True."
        ),
    )

    # -- Performance options --

    profile_mmap: bool = Field(
        default=False,
        description=(
            "Include mmap()-based allocations in the heap profile. "
            "Captures memory not managed by malloc/free. "
            "Default: False."
        ),
    )
    only_mmap_profile: bool = Field(
        default=False,
        description=(
            "Profile only mmap() allocations, ignoring malloc/free. "
            "Use for programs that rely primarily on mmap for memory "
            "management. Default: False."
        ),
    )

    # -- Filtering options --

    exclude_functions: List[str] = Field(
        default_factory=list,
        description=(
            "Function names (or regular expressions) that every pprof "
            "call of the post-run steps leaves out: they are joined "
            "with '|' into one --ignore pattern. Default: [] (empty)."
        ),
    )
    include_only_functions: List[str] = Field(
        default_factory=list,
        description=(
            "Function names (or regular expressions) that every pprof "
            "call of the post-run steps focuses on: they are joined "
            "with '|' into one --focus pattern. Default: [] (include "
            "all)."
        ),
    )

    # -- Post-processing options --

    pprof_binary: str = Field(
        default="google-pprof",
        description=(
            "Name or absolute path of the pprof program run inside the "
            "service's container after profiling completes. "
            "Default: 'google-pprof' (the name under which the profile "
            "image's google-perftools package installs it)."
        ),
    )

    pprof_options: List[str] = Field(
        default_factory=list,
        description=(
            "Additional command-line options passed, each as one "
            "argument, to every pprof call of the post-run steps (the "
            "heap analysis, the text report and the PDF). Example: "
            "['--nodecount=50', '--inuse_space']. Default: [] (empty)."
        ),
    )

    # Universal validators for flexible type conversion
    @field_validator("heap_profile_allocation_interval", mode="before")
    @classmethod
    def validate_allocation_interval(cls, v):
        """Convert string/float to integer for allocation interval."""
        if v is None:
            return v
        return validate_integer_field(v, "heap_profile_allocation_interval")

    @field_validator("heap_profile_inuse_interval", mode="before")
    @classmethod
    def validate_inuse_interval(cls, v):
        """Convert string/float to integer for inuse interval."""
        if v is None:
            return v
        return validate_integer_field(v, "heap_profile_inuse_interval")

    @field_validator("heap_profile_time_interval", mode="before")
    @classmethod
    def validate_time_interval(cls, v):
        """Convert string/float to integer for time interval."""
        if v is None:
            return v
        return validate_integer_field(v, "heap_profile_time_interval")
