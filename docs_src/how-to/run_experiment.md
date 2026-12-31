# Run an Experiment

How to execute PANTHER experiments and inspect results.

## Quick Run

From the root of a clone of the repository, with PANTHER installed from it in editable mode (see [Installation](../INSTALL.md)):

```bash
panther run --config experiment-config/base/experiment_config_example_minimal_docker.yaml
```

## Validate Before Running

```bash
panther config validate --config your_config.yaml
```

## Execution Phases

PANTHER experiments follow a four-phase model:

1. **Initialization** -- Config loading and validation
2. **Plugin Loading** -- Service discovery and command generation
3. **Environment Deployment** -- Docker image builds and network setup
4. **Test Execution** -- Scenario execution with metrics collection

## Inspecting Results

Each run writes one folder, `outputs/<date>_<time>/`, such as `outputs/2025-01-31_14-30-00/`. A name given with `--experiment-name` is added to the folder's name:

```bash
ls outputs/          # List experiment runs
```

## Common Options

| Option | Description |
|--------|-------------|
| `--config` | Path to experiment YAML |
| `--debug` | Enable debug logging; it goes before the command: `panther --debug run ...` |
| `--verbose` | Verbose output |

## Troubleshooting

!!! warning "Docker Required"
    Most experiments require Docker. Ensure Docker is running before starting.

!!! tip "Force Rebuild"
    Set `docker.force_build_docker_image: true` in config to rebuild images.
