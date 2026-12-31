"""Google Performance Tools CPU profiler configuration schema."""

from typing import List, Optional

from pydantic import Field

from panther.config.core.models.environment import ExecutionEnvironmentConfig


class GperfCpuConfig(ExecutionEnvironmentConfig):
    """Google Performance Tools (gperftools) CPU profiling configuration.

    Uses ``libprofiler.so`` from gperftools to perform statistical CPU profiling
    of C/C++ services. The profiler periodically samples the call stack to
    identify CPU-intensive code paths and hot functions. Use when investigating
    performance bottlenecks or comparing CPU usage across protocol
    implementations.

    Note: This is gperftools (the Google performance library), not GNU gperf
    (the perfect hash function generator).

    GPerf CPU profiles *where time is spent*, while GPerf Heap profiles *where
    memory is allocated*. They use different libraries (``libprofiler`` vs.
    ``libtcmalloc``) and produce different output formats.

    gperftools writes the CPU profile when the program exits by itself. A
    service that the run timeout or the teardown ends, as a server normally is,
    leaves an empty CPU profile and no usable PDF.

    Related execution environments:
        - GPerf Heap: Memory allocation profiling (also gperftools-based).
        - Memcheck: Memory error detection (Valgrind, much slower).
        - Strace: Syscall-level tracing for I/O bottleneck analysis.

    Inherited fields from ``ExecutionEnvironmentConfig``:
        - ``enabled``: false leaves this entry out of its test at load (default: True).

    Example YAML::

        execution_environment:
          - type: gperf_cpu
            sampling_frequency: 200
            generate_pdf: true
            profile_children: true
    """

    # Plugin type identifier -- do not change.
    type: str = Field(
        default="gperf_cpu",
        description="Execution environment type",
    )

    # -- Profiler library configuration --

    profiler_library: Optional[str] = Field(
        default=None,
        description=(
            "Absolute path to libprofiler.so. When None, "
            "/usr/lib/x86_64-linux-gnu/libprofiler.so.0 is preloaded (the "
            "x86_64 Debian/Ubuntu path; set this on other architectures). "
            "Default: None."
        ),
    )

    # -- Profiling options --

    sampling_frequency: Optional[int] = Field(
        default=None,
        description=(
            "CPU profiling sampling frequency in Hz. Higher values "
            "give finer granularity but increase overhead. "
            "When None, gperftools uses its built-in default of 100 Hz. "
            "Example: 200 for higher resolution. Default: None."
        ),
    )
    use_realtime_signal: bool = Field(
        default=False,
        description=(
            "Use a POSIX realtime signal (SIGRTMIN+N) instead of "
            "SIGPROF for sampling. Avoids conflicts when the "
            "profiled program also uses SIGPROF. Default: False."
        ),
    )

    # -- Output configuration --

    output_file: Optional[str] = Field(
        default=None,
        description=(
            "Path for the CPU profile output file. When None, defaults "
            "to /tmp/cpu_profile.prof at runtime. Default: None."
        ),
    )
    generate_pdf: bool = Field(
        default=True,
        description=(
            "Generate a PDF call-graph visualization from the profile "
            "data using pprof after profiling completes. Requires "
            "graphviz to be installed. A service that the run timeout or "
            "the teardown ends, as a server normally is, leaves an empty "
            "CPU profile and no usable PDF. Default: True."
        ),
    )

    # -- Performance options --

    profile_children: bool = Field(
        default=True,
        description=(
            "Keep the CPU profiles of child processes. The main profile is "
            "written by the first process that loads the profiler, the service "
            "command itself. A child that inherits the profiler writes its own "
            "profile beside the main one; gperftools names it "
            "'<profile>_<pid>'. When False, a post-run step removes those "
            "child profiles and keeps only the main profile. When the command "
            "is a launcher (a shell script or an interpreter that starts the "
            "program as a child, or that execs it), the program's own profile "
            "is written under a child profile's name, so False can remove it. "
            "Default: True."
        ),
    )

    # -- Filtering options --

    exclude_functions: List[str] = Field(
        default_factory=list,
        description=(
            "List of function names (or patterns) to exclude from "
            "profiling output during pprof post-processing. The names are "
            "joined with '|' into one regular expression (pprof's "
            "--ignore). Default: [] (empty)."
        ),
    )
    include_only_functions: List[str] = Field(
        default_factory=list,
        description=(
            "List of function names (or patterns) to include "
            "exclusively in profiling output. When non-empty, only "
            "matching functions appear. The names are joined with '|' "
            "into one regular expression (pprof's --focus). "
            "Default: [] (include all)."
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
            "Additional command-line options passed to the pprof tool "
            "during post-processing. Example: "
            "['--nodecount=50', '--focus=quic_']. Default: [] (empty)."
        ),
    )
