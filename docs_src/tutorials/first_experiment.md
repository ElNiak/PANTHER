---
status: new
---

# Your First Experiment

This tutorial walks you through running your first PANTHER experiment using Docker Compose.

## Prerequisites

- Docker installed and running
- A clone of the PANTHER repository, which holds the example configurations, with PANTHER installed from it in editable mode: see [Installation](../INSTALL.md), Option B

## The Experiment Configuration

PANTHER experiments are defined in YAML files. Here's a minimal Docker-based experiment, the first test of the Quick Start configuration:

```yaml
--8<-- "experiment-config/protocols/quic/quic_demo_quickstart.yaml:1:38"
```

!!! tip "Configuration Structure"
    `tests` holds the experiment; `logging`, `paths` and `docker` are optional settings.

## Running the Experiment

From the root of the clone, run this test alone:

```bash
panther run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml --test "QUIC Connection (PicoQUIC)"
```

## Understanding the Output

PANTHER follows a **four-phase execution model**:

1. **Initialization** -- Loads and validates your configuration
2. **Plugin Loading** -- Discovers plugins, creates service managers
3. **Environment Deployment** -- Builds Docker images, sets up networks
4. **Test Execution** -- Runs scenarios, collects results

Results are stored in one folder per run, `outputs/<date>_<time>/`.

!!! note "This test ends as failed"
    Only a tester can confirm a success, and this test has none. PANTHER therefore reports it as failed, with exit code 1, also when the connection worked. To see whether it did, read `logs/client/runtime/stdout.log` in the test's folder.

## Next Steps

- [Configuration Guide](../how-to/configuration.md) -- Customize your experiments
- [Write a Plugin](writing_a_plugin.md) -- Extend PANTHER
- [Architecture](../explanation/plugin_system.md) -- Understand the internals
