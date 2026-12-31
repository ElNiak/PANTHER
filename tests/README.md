# PANTHER Test Suite

## Overview

Tests for the PANTHER framework covering core functionality, plugin system, CLI,
configuration parsing, event handling, and Docker-based experiment execution.
Tests are organized by type (unit, integration, e2e, property-based, performance)
with the bulk of active tests under `tests/unit/`.

## Test Structure

```text
tests/
├── conftest.py                          # Root fixtures
├── unit/                                # Fast tests, no external dependencies
│   ├── observers/                       # Observer pattern tests
│   ├── plugins/                         # Plugin system tests
│   │   ├── environments/                # Network & execution environment plugins
│   │   │   ├── execution_environment/   # Helgrind, memcheck, strace, gperf, iterations
│   │   │   └── network_environment/     # Localhost, Shadow NS resolvers
│   │   ├── protocols/                   # Protocol plugins
│   │   └── services/                    # Service template & command generation
│   ├── test_builder_metrics/            # Build metrics
│   ├── test_cli/                        # CLI command tests
│   ├── test_config/                     # Configuration parsing & validation
│   ├── test_config_utils/               # Configuration helpers
│   ├── test_core/                       # Core framework (docker builder, commands, etc.)
│   ├── test_events/                     # Event system tests
│   ├── test_plugins/                    # Plugin discovery & registration
│   ├── test_refactoring/                # Refactoring regression tests
│   ├── test_tools/                      # Tutorials & documentation tools
│   ├── test_webapp/                     # Web dashboard
│   ├── test_build_paths_contract.py
│   ├── test_ci_jobs_can_run_the_suite.py
│   ├── test_ci_outside_actions_are_fixed_to_a_commit.py
│   ├── test_ci_pull_request_jobs_write_to_no_branch.py
│   ├── test_config_inheritance.py
│   ├── test_docker_cleanup_spares_what_a_test_did_not_make.py
│   ├── test_docker_version.py
│   ├── test_event_manager_singleton.py
│   ├── test_import_health.py
│   ├── test_non_critical_commands.py
│   ├── test_plugin_manager_singleton.py
│   ├── test_silent_broad_handlers.py
│   ├── test_suite_structure.py
│   └── test_the_quick_check_of_a_pull_request.py
├── cli/                                 # Click CLI unit & integration tests
│   ├── unit/core/                       # CLI base & main entry
│   ├── unit/commands/                   # Individual command tests
│   └── integration/                     # Workflows over several commands
├── functional/                          # Placeholder resolution & failure scenarios
├── integration/                         # Component interaction tests, some requiring Docker
├── e2e/                                 # End-to-end workflow tests
├── property_based/                      # Hypothesis property-based tests
├── performance/                         # Benchmark & performance tests
├── config/                              # Additional config tests
├── core/                                # Additional core tests
├── fixtures/                            # Shared test utilities
├── plugins/                             # Additional plugin tests
└── tests_ressources/                    # Test data files
```

## Running Tests

```bash
# Unit tests (fast, no external dependencies)
pytest tests/ -n auto -m unit

# Integration tests that need no Docker
pytest tests/ -n auto -m "integration and not requires_docker"

# Tests that need Docker, in one process (skipped without Docker)
pytest tests/ -n0 -m requires_docker

# With coverage enforcement
pytest tests/ -n auto --cov=panther --cov-fail-under=70

# Specific directory
pytest tests/unit/test_core/ -v

# Single test file
pytest tests/unit/test_core/test_docker_builder_tag_generation.py -v

# Property-based tests
pytest tests/ -n auto -m property_based

# Click CLI tests
pytest tests/cli/ -n auto -v
```

### On GitHub

The check `pytest` runs `tests/unit`, for pull requests into `production` and for each
push to it. `ci.yml` also runs `tests/property_based`, `tests/integration` and
`tests/performance`, and lets failures in the last two pass; it starts only while GitHub
has it enabled.

No workflow runs `tests/cli`, `tests/config`, `tests/core`, `tests/e2e`,
`tests/functional` or `tests/plugins`. Run them yourself when your change touches them.

## Test Markers

Defined in `pytest.ini` at the repository root. The most used ones:

| Marker             | Description                              |
|--------------------|------------------------------------------|
| `unit`             | Fast, no external dependencies           |
| `integration`      | Component interaction, may require Docker |
| `e2e`              | Full workflow tests                      |
| `property_based`   | Property-based tests using Hypothesis    |
| `requires_docker`  | Tests that require Docker to be running  |
| `requires_network` | Tests that require network access        |
| `requires_ivy`     | Tests that require Ivy tester            |
| `slow`             | Tests that take more than 10 seconds; skipped unless `--run-slow` is given |

`tests/conftest.py` adds the category markers (`unit`, `integration`, `e2e`, `functional`,
`performance`, `property_based`) from the folder a test is in; do not write them by hand.

## Coverage

- **Minimum threshold**: 70%, checked when `--cov-fail-under=70` is given as above
- **Source**: `panther/` package with branch coverage enabled
- **Reports**: terminal by default; add `--cov-report=html` or `--cov-report=xml` for the others

Coverage configuration is in `.coveragerc`, which coverage reads instead of the
`[tool.coverage]` sections of `pyproject.toml`.

## Writing New Tests

- Place unit tests, fast and with no external dependencies, in `tests/unit/` under the
  appropriate subdirectory.
- Use `@pytest.mark.requires_docker` for tests that need Docker. After each of them the
  suite removes the new containers and images that have PANTHER's label, or the whole
  word `test`, `tests` or `panther` in the container's name or in the image's name before
  the tag. Give such a name to what your test makes. Do not run PANTHER itself meanwhile:
  what it makes has the label too. Anything else that is new stays, and a warning names it
  (`pytest.ini` hides warnings, `-o addopts=` shows them). An image that lost its tag
  during the test gets it back, if it still exists. But when another image that stays has
  the tag by then, for example one that you built meanwhile, the tag stays there. A
  warning names the tag in both cases. A run of PANTHER inside a test can delete an older
  PANTHER image that it built again. These tests wait for each other, also in several
  processes of one user with the same temporary folder, so one process (`-n0`) is enough.
- Place Hypothesis-based tests in `tests/property_based/`.
- Follow existing naming convention: `test_<module_name>.py`.
- Use fixtures from `conftest.py` files in each directory.
- Keep unit tests isolated -- mock external services and Docker calls.
