# Output Collection Tests

Three tests here check which log folder PANTHER uses for a service in each of its network
environments: Docker Compose, a localhost single container, and Shadow. The other seven work on
files that they create themselves and on mock objects; they do not call PANTHER's collection code.

## Test Structure

```text
tests/integration/output_collection/
├── README.md                           # This file
├── conftest.py                         # Test fixtures and utilities
├── test_edge_cases.py                  # Edge case and performance tests
├── quick_e2e_test.py                   # Script, not collected by pytest
├── run_tests.py                        # Script, not collected by pytest
├── test_configs/                       # Experiment configurations
├── test_services/                      # Mock service that writes output files
└── test_templates/                     # Dockerfile and entrypoint of the mock service
```

`test_edge_cases.py` is the only file with tests. The configurations and `quick_e2e_test.py` name a
service plugin, `test_output_service`, that is not in the repository, and `run_tests.py` calls a check
script, `validate_e2e_setup.py`, that is not there either: no experiment runs here.

## What the Tests Cover

**With PANTHER's code**:
- The log folder of a service in each of the three environments. Under Shadow, the service's own
  folder comes before `shadow-results`

**Without PANTHER's code**, on files that the test creates:
- File name patterns, written in the test, that find additional key log and packet capture files
- An empty folder and a missing folder
- Registering empty files with a mock collector
- A file without read permission
- Timing of registering the files of 10 services with a mock collector (< 1 second)
- Timing of registering large files, up to 1 MB, with a mock collector (< 0.5 seconds)
- Registering the files of 5 services at the same time with a mock collector (< 2 seconds)

The tests use temporary folders and mock objects. They need no Docker.

## Running the Tests

From the repository root, with PANTHER and its test dependencies installed
(`pip install -e ".[tests]"`):

```bash
# All output collection tests
pytest tests/integration/output_collection/ -v

# The same tests by marker, wherever they are
pytest tests/ -v -m "output_collection"

# Performance tests only
pytest tests/integration/output_collection/ -v -k "Performance"
```

## Related Files

- `panther/plugins/environments/network_environment/base_network_environment.py` - Base output collection implementation
- `panther/plugins/environments/network_environment/*/` - Environment-specific implementations
- `pytest.ini` - Pytest configuration with markers
