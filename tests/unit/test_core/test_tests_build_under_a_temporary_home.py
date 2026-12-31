"""A test here builds under a temporary HOME and leaves the build variables alone.

A DockerBuilder makes its image cache's folder, ``~/.panther``, whenever it is
built, and writes three build variables straight into os.environ. A
PluginManager or an ExperimentManager builds one. The test_core conftest gives
every test a temporary HOME, whether or not the test asks for ``home``, and puts
the three variables back after it.
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from panther.core.docker_builder.docker_builder import DockerBuilder

DEVELOPER_HOME = Path.home()
#: The build variables a DockerBuilder sets in os.environ when it is built. It
#: can also set DOCKER_HOST, which the conftest does not put back.
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")


def build_a_docker_builder(client):
    """Build a fresh DockerBuilder whose Docker client is ``client``.

    Args:
        client: The client ``docker.from_env`` returns.

    Returns:
        The new builder.
    """
    errors = MagicMock()
    errors.DockerException = type("DockerException", (Exception,), {})
    errors.ImageNotFound = type("ImageNotFound", (Exception,), {})
    errors.NotFound = type("NotFound", (Exception,), {})
    errors.APIError = type("APIError", (Exception,), {})
    errors.BuildError = type("BuildError", (Exception,), {})
    DockerBuilder.reset_singleton()
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_module:
        docker_module.from_env.return_value = client
        docker_module.errors = errors
        return DockerBuilder.get_instance(build_log_file=False)


def assert_cache_under_the_temporary_home(builder):
    """Check that the builder's image cache file is in the temporary HOME's ~/.panther.

    Args:
        builder: The DockerBuilder to check.
    """
    cache_file = builder.image_cache.cache_file
    assert cache_file.parent == Path.home() / ".panther"
    assert not cache_file.is_relative_to(DEVELOPER_HOME / ".panther")


def test_a_test_core_test_runs_under_a_temporary_home(mock_docker_client):
    """A test that does not ask for ``home`` still builds under a temporary HOME."""
    assert Path.home() != DEVELOPER_HOME

    assert_cache_under_the_temporary_home(build_a_docker_builder(mock_docker_client))


@pytest.mark.parametrize(
    ("fixture_name", "builder_of"),
    (
        ("real_plugin_manager", lambda manager: manager.docker_builder),
        (
            "real_experiment_manager",
            lambda manager: manager.plugin_manager.docker_builder,
        ),
    ),
    ids=("real_plugin_manager", "real_experiment_manager"),
)
def test_the_manager_fixtures_build_under_a_temporary_home(
    request, fixture_name, builder_of
):
    """The plugin and experiment manager fixtures build their DockerBuilder there."""
    manager = request.getfixturevalue(fixture_name)

    assert_cache_under_the_temporary_home(builder_of(manager))


class TestATestLeavesTheBuildVariablesAsItFoundThem:
    """A DockerBuilder sets the build variables; the conftest puts them back.

    The class fixture unsets them first, so they are unset again after the test.
    It is set up before the test's own fixtures, the conftest's included, and
    torn down after them, so it reads the variables once the test is over.
    """

    @pytest.fixture(scope="class", autouse=True)
    def build_variables_unset(self):
        """Unset the build variables, and check they are unset after the test."""
        saved = {name: os.environ.pop(name, None) for name in BUILD_VARIABLES}
        yield
        left = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value
        assert left == dict.fromkeys(BUILD_VARIABLES)

    def test_a_build_sets_the_build_variables_while_the_test_runs(
        self, mock_docker_client
    ):
        """Building a DockerBuilder sets all three."""
        build_a_docker_builder(mock_docker_client)

        assert {name: os.environ.get(name) for name in BUILD_VARIABLES} == {
            name: "1" for name in BUILD_VARIABLES
        }


class TestATestPutsBackTheBuildVariablesItFoundSet:
    """A build variable set before the test has its value again after it.

    The class fixture sets each build variable to "0" before the test and its
    fixtures, and reads them once the test is over.
    """

    @pytest.fixture(scope="class", autouse=True)
    def build_variables_set_to_zero(self):
        """Set the build variables to "0", and check they are "0" after the test."""
        saved = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        os.environ.update(dict.fromkeys(BUILD_VARIABLES, "0"))
        yield
        left = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert left == dict.fromkeys(BUILD_VARIABLES, "0")

    def test_a_build_sets_the_build_variables_over_the_values_found(
        self, mock_docker_client
    ):
        """Building a DockerBuilder sets all three to "1" while the test runs."""
        build_a_docker_builder(mock_docker_client)

        assert {name: os.environ.get(name) for name in BUILD_VARIABLES} == {
            name: "1" for name in BUILD_VARIABLES
        }
