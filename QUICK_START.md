# QUIC(k) Start — Your First Experiment 🚀

This guide shows how to run a simple **client ↔ server experiment** with **PANTHER** and
inspect the results. First install PANTHER from a clone, in editable mode (Option B of the
[Installation Guide](INSTALL.md)), and run the commands below from the root of that clone: the PyPI package
holds neither the `experiment-config/` folder nor the sources of the Ivy tester's image, which the second
test needs.

We use **QUIC** as a concrete example because multiple ready-made QUIC
implementations ship with PANTHER, **yet the exact same steps apply to
MiniP, BGP, a custom protocol plugin, or any future protocol you add**.

> [!NOTE]
> "System Requirements"
> **Target platform:** Linux (x86-64) or Mac with Docker >= 27 (and Docker Buildx >= 0.17.0 for Buildx builds)
> **Estimated time (the first time):** about 10 minutes without the Ivy tester and about 30 minutes with it, depending on your computer. Most of it is the building of the container images; the Ivy tester's takes the longest.

---

## 1 — Write a Minimal Experiment (YAML)

> [!NOTE]
> "Experiments vs Tests"
> In PANTHER, an **experiment** is the overall configuration file that defines what to run, while **tests** are individual scenarios within that experiment. A single experiment can contain multiple tests, each with its own configuration, network setup, and measurements.


```yaml
# Basic logging configuration
logging:
  level: INFO  # Controls how much detail you see (DEBUG for troubleshooting)

# Where to save experiment results
paths:
  output_dir: outputs  # All results saved in 'outputs' folder

# Docker container settings
docker:
  force_build_docker_image: true  # Rebuild images even when they exist (false reuses them for faster reruns)

# Tests define what protocols and implementations to run
tests:
  - name: "QUIC Connection (PicoQUIC)"
    description: "My first experiment - basic QUIC client-server test"
    network_environment:
      type: docker_compose  # Run in separate Docker containers
    services:
      server:
        implementation:
          name: picoquic      # Use PicoQUIC implementation
          type: iut           # IUT = Implementation Under Test
        protocol:
          name: quic          # Test QUIC protocol
          version: rfc9000    # Use official QUIC standard
          role: server        # This service acts as server
      client:
        implementation:
          name: picoquic      # Same implementation for client
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client        # This service acts as client
          target: server      # Connect to the 'server' service above
    steps:
      wait: 15              # Run test for 15 seconds
  - name: "QUIC Connection Tested (PicoQUIC)"
    description: "My second experiment"
    network_environment:
      type: docker_compose
    execution_environment: # strace traces the IUT, not the tester
      - type: strace
    services:
      server:
        timeout: 100
        implementation:
          name: panther_ivy
          type: testers
          test: quic_client_test_max
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "4443:4443"
          - "4987:4987"
      client:
        timeout: 100
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
    steps:
      wait: 400
```

---

## 2 — Run the Experiment


> [!NOTE]
>  "Docker Buildx"
> PANTHER builds this guide's images with Docker Buildx by default, which must be version 0.17.0 or later
> (`docker buildx version` prints yours). Keep that default: the Ivy tester's image is built with
> Buildx even when a configuration sets `docker.use_buildx: false`.


Run the experiment with the `panther` command:

```bash
# Preview what will happen (optional dry run) without building images and running them.
panther --debug run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml --dry-run

panther run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml --dry-run --verbose

# Run the actual experiment
panther --debug run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml --verbose
```

PANTHER validates the YAML, then runs the two tests one after the other under
Docker Compose. The run builds the images of its tests, even if an earlier run
left them; an image that both tests use is built once. Each test starts its two
containers. The first test then waits at most 15 s, the second until its tester
ends, at most 400 s. The results go to `outputs/`.

The first test always ends as failed, and the run with exit code 1, also when the
connection worked: only a tester can confirm a success, and that test has none. Look
at its client's `runtime/stdout.log` instead (see section 3).

At present, expect the second test to end as failed too. Its tester does not stop when the
client closes the connection: it usually goes on until its limit of 100 s, and the report
then says that it "never printed test_completed". This is no finding against picoquic. The
client's `runtime/stdout.log` shows whether the connection worked: look for
`All done, Closing the connection.` The lines `Connection end with local error 0x433` and
`Client exit with code = -1` at its end also appear after a good connection.

> [!NOTE]
>  "Alternative Test Configuration"
> You can also test with built-in examples:
> ```bash
> panther run --config experiment-config/base/experiment_config_example.yaml
> ```

---

## 3 — Inspect Results

PANTHER creates a timestamped output directory with subfolders for each test:

```text
outputs/
└── <date>_<time>/                  # one folder per run, such as 2025-01-31_14-30-00
    ├── metrics/                    # experiment metrics (only with metrics turned on, such as by --enable-metrics)
    ├── EXPERIMENT_REPORT.md        # the result of each test, for people: read this first
    ├── experiment_summary.json     # the same results, for programs
    ├── experiment.log              # high-level timeline + any errors
    ├── experiment_config.yaml      # the configuration that ran; a plugin's own settings only when they differ from its defaults or were set
    ├── 0_QUIC_Connection__PicoQUIC_/  # first test results
    │   └── logs/                   # one folder per service, beside Docker's own logs
    │       ├── server/             # server container logs and artifacts
    │       │   ├── runtime/        # output of the server process
    │       │   │   ├── stdout.log  # its standard output
    │       │   │   └── stderr.log  # its standard error
    │       │   └── server_cpu_profile_<timestamp>.prof  # CPU profile (if the test uses gperf_cpu)
    │       └── client/             # client container logs and artifacts
    │           ├── runtime/        # output of the client process
    │           │   ├── stdout.log  # its standard output
    │           │   └── stderr.log  # its standard error
    │           └── client_cpu_profile_<timestamp>.prof  # CPU profile (if the test uses gperf_cpu)
    └── 1_QUIC_Connection_Tested__PicoQUIC_/  # second test results
        └── logs/                   # one folder per service, beside Docker's own logs
            ├── server/             # logs and artifacts of the tester's container
            │   ├── stdout.log      # tester process standard output
            │   └── stderr.log      # tester process standard error
            └── client/             # client container logs and artifacts
                ├── runtime/        # output of the client process
                │   ├── stdout.log  # its standard output
                │   └── stderr.log  # its standard error
                ├── client_strace_log_<timestamp>.log      # system call trace of the IUT (from strace)
                └── client_strace_summary_<timestamp>.txt  # summary of that trace (from strace)
```

Each test's folder also holds `test_config.yaml`: that test alone, as a
configuration file. To run the test again, give the file to
`panther run --config`.

---

## 4 — Next Steps 🧭

| Idea                      | How                                                             |
| ------------------------- | --------------------------------------------------------------- |
| **Test another protocol** | Change `protocol.name` (e.g. `minip`) and swap implementations. |
| **Use Shadow NS**         | `network_environment.type: shadow_ns` + `network` (latency, jitter, packet loss), `general.stop_time`. |
| **Add formal testing**    | Add tester: `name: panther_ivy`, `test: quic_server_test_stream`. |
| **Single-container mode** | `network_environment.type: localhost_single_container`.         |
| **Create a new plugin**   | See the [Plugin Development Guide](panther/plugins/__init__.py) or run `panther create plugin <type> <name>` (a service also takes `--protocol <protocol>`). |
| **Collect metrics**       | Add `--enable-metrics` to `panther run`; the run's `metrics/` folder then holds the figures. |


Enjoy experimenting—whether with QUIC **or any protocol you plug in**!

Check the existing tests configuration at `experiment-config/**/*.yaml` !
