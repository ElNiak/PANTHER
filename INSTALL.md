# PANTHER Installation Guide

## Overview

This document provides instructions for installing and setting up the PANTHER system on your environment.

## Prerequisites

> [!WARNING]
> "System requirements"
> Running PANTHER requires root-level Docker access and can consume significant system resources
> during protocol testing. Ensure adequate disk space (>=20GB) for container images.

- Operating System: Linux, macOS
- Docker v27 or higher
- Docker Compose v2 (the `docker compose` command; part of Docker Desktop, a separate package on some Linux systems)
- Docker Buildx v0.17.0 or higher for Buildx builds (PANTHER passes `docker buildx build --debug`)
- Python 3.10 or higher
- pip (Python package manager)
- Git (for cloning the repository)

> [!NOTE]
>  "Dependencies"
> `pyproject.toml` is the source of truth for all Python dependencies and project metadata.

> [!NOTE]
> PANTHER is beta software: commands and settings can still change, and some unused or unfinished code remains.

> [!NOTE]
> **ARM machines, such as a Mac with Apple silicon:** support is incomplete. With Docker Buildx, PANTHER builds
> `linux/amd64` images there by default, which Docker runs under emulation. With `docker.target_platform: linux/arm64`
> it builds native images; some tools do not support that. The Ivy tester then needs `z3_source: pip` in its
> `implementation` block, because the Z3 it builds by default crashes on ARM.

## Installation Steps

### Option A — From PyPI *(easiest)*

>  [!TIP]
> "Simplest installation"
> The package can run your own configurations with the implementations under test that PANTHER ships, such as picoquic.
> It holds neither the example configurations nor the sources from which the Ivy tester's image is built.
> To run the examples or the Ivy tester, clone the repository and install from it in editable mode (Option B).

> [!WARNING]
> "Development Warning"
> If you plan to contribute to PANTHER development, consider installing from source (Option B).

```bash
# optional but recommended
python -m venv .venv; source .venv/bin/activate
pip install "panther-net"
```

`panther-net` is the official PyPI package that bundles the core engine, the built-in plugins, and the `panther` command.
The Ivy tester is listed among the plugins, but its image can only be built from a clone that is installed in editable mode.
Upgrade later with `pip install -U "panther-net"`.

#### CLI Verification and Setup

After installation, verify that the CLI is working:

```bash
# Verify installation
panther --version

# Get help and explore commands
panther --help
panther run --help
panther config --help
```

### Option B — From Source *(for the examples, the Ivy tester and development)*

#### B.1 - Clone the Repository

```bash
git clone --recurse-submodules https://github.com/ElNiak/PANTHER.git;
# If submodule not cloned initially ;)
cd PANTHER;
git submodule update --init --recursive;
# Check that 'python" points to Python 3.10+ (otherwise use 'python3')
python -m venv .venv && source .venv/bin/activate;
```

#### B.2.a - 🔧 **Recommended: Using the Builder Script** *(cross-platform)*

For development work, we **highly recommend** using the included Python builder script:
```bash
# After cloning and setting up your environment:
python panther_builder.py package-dev    # Install in development mode
python panther_builder.py docs           # Build documentation
python panther_builder.py clean          # Clean build artifacts
```

More details with:
```bash
# (.venv)
python panther_builder.py --help         # See all available commands
```

With output similar to:
```text
usage: panther_builder.py [-h]
                          [{package,package-dev,package-test,clean,install-local,docs,serve-docs,deploy-docs,zip-outputs,help}]

PANTHER Build Script (bootstrap)

positional arguments:
  {package,package-dev,package-test,clean,install-local,docs,serve-docs,deploy-docs,zip-outputs,help}
                        Command to execute

options:
  -h, --help            show this help message and exit

Note: Most commands are now available via the PANTHER CLI.
Install with 'pip install -e .' then use 'panther build', 'panther docs', etc.

Bootstrap commands:
    python panther_builder.py package-dev    # Editable install
    python panther_builder.py clean          # Clean artifacts
```

#### B.2.b - Manually

```bash
# (.venv)
# For regular installation (without the Ivy tester, whose image is built from the clone's submodules)
pip install --no-cache --upgrade pip setuptools wheel packaging build
pip install .

# For development installation (editable mode)
pip install --no-cache --upgrade pip setuptools wheel packaging build
pip install --no-cache -e .

# For installation with specific extras
pip install --no-cache -e ".[tests]"  # Install with testing dependencies
pip install --no-cache -e ".[lint]"   # Install with linting dependencies
pip install --no-cache -e ".[doc]"    # Install with documentation dependencies

# Install with multiple extras (For Mac you might want --prefer-binary)
pip install --no-cache -e ".[tests,lint,doc]"
```

Both methods read dependencies from **`pyproject.toml`**.

---

### Shell Completion

PANTHER uses Click for its CLI. To enable shell completion:

```bash
# For Zsh
eval "$(_PANTHER_COMPLETE=zsh_source panther)"

# For Bash
eval "$(_PANTHER_COMPLETE=bash_source panther)"
```

> [!NOTE]
> If you have installed both remote and local version of Panther (dev),
> I recommend you to use `python -m panther` to be sure to run the dev version.

---

### Verify Installation

After installation, you can verify that PANTHER was installed correctly:

```bash
# (.venv)
# Check the installed version
python -c "import panther; print(panther.__version__)"

# Run the CLI help command
panther --help
```

## CLI Quick Start

### Your First Experiment

With PANTHER installed from a clone in editable mode (Option B), check a configuration from the root of the clone
without running it, then run it:

```bash
panther run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml --dry-run
panther run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml
```

The [Quick Start Guide](QUICK_START.md) explains this configuration and the files that its run writes.

> [!WARNING]
> "Work in Progress"
> The CLI is being actively developed. Some commands may change in future releases.

> [!NOTE]
> The first Docker build for the Ivy tester takes approximately 30 minutes due to Z3 and Ivy compilation.
> Subsequent builds use Docker layer caching and are much faster.

## Troubleshooting

### Common Issues

- **Missing dependencies**: Make sure all prerequisites are installed
- **Permission errors**: Check that the virtual environment is active (`source .venv/bin/activate`); do not install with sudo
- **Version conflicts**: Ensure you're using compatible versions of dependencies

## Getting Help

- Documentation: [https://elniak.github.io/PANTHER](https://elniak.github.io/PANTHER)
- Issues: [GitHub Issues](https://github.com/ElNiak/PANTHER/issues)

## License

PANTHER is licensed under MIT. See the LICENSE.md file for more details.

## Next Steps

After successful installation, follow the [Quick Start Guide](QUICK_START.md) to run your first experiment.
