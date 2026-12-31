"""CPU profiling execution environment via Google Performance Tools.

Uses gperftools `libprofiler.so` to collect CPU profiling data
from services under test and, when generate_pdf is set (the
default), renders a call-graph PDF with the pprof program that
pprof_binary names (`google-pprof` by default).

Key features:
    - Configurable sampling frequency
    - Child process profiles, kept or removed (profile_children)
    - Function include/exclude filters
    - PDF call-graph generation

See `GperfCpuConfig` for all configuration options.
"""
