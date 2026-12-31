"""Tests for ConfigLoadingMixin.load_full_config() and load_global_config()."""

import asyncio
import contextlib
import importlib
import importlib.util
import logging
import os
import threading
from collections import UserDict
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.config import validate
from panther.cli.commands.run import run
from panther.config.core import manager as config_manager
from panther.config.core.components.builders import (
    ExperimentBuilder,
    GlobalConfigBuilder,
)
from panther.config.core.components.validators import BusinessRulesValidator
from panther.config.core.mixins import config_loading
from panther.config.core.mixins.config_loading import ConfigLoadingMixin
from panther.config.core.mixins.validation_ops import ValidationOperationsMixin
from panther.config.core.models.experiment import ExperimentConfig
from panther.config.core.models.global_config import (
    FeatureLogLevelsConfig,
    GlobalConfig,
    LoggingConfig,
    LoggingLevel,
)
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.exceptions.experiment_exceptions import ConfigurationError
from panther.plugins.plugin_manager import PluginManager
from panther.webapp.services.experiment_service import ExperimentService

# The module itself, for ``patch.object`` to replace its ExperimentManager
experiment_manager_module = importlib.import_module("panther.core.experiment_manager")

#: Every environment variable that overrides a global setting.
OVERRIDES = (
    "PANTHER_LOG_LEVEL",
    "PANTHER_OUTPUT_DIR",
    "PANTHER_PLUGIN_DIR",
    "PANTHER_BUILD_IMAGES",
    "PANTHER_FAST_FAIL",
    "PANTHER_LOG_COLORS",
    "PANTHER_METRICS_ENABLED",
)


class RecordList(logging.Handler):
    """Keep every record a logger passes, at any level."""

    def __init__(self):
        super().__init__(logging.NOTSET)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class StubManager(ConfigLoadingMixin, ValidationOperationsMixin):
    """Minimal stub composing the loading and validation mixins, as the manager does."""

    def __init__(self):
        super().__init__()
        self.panther_dir = None
        self.current_global_config = None
        self.current_experiment_config = None


class TestLoadFullConfig:
    """Test the unified load_full_config() entry point."""

    @pytest.fixture
    def manager(self):
        return StubManager()

    @pytest.fixture
    def minimal_config_file(self, tmp_path):
        """Create a minimal valid experiment config file."""
        config = {
            "logging": {"level": "DEBUG"},
            "tests": [
                {
                    "name": "test1",
                    "network_environment": {"type": "docker_compose"},
                    "services": {
                        "server": {
                            "implementation": {"name": "picoquic", "type": "iut"},
                            "protocol": {
                                "name": "quic",
                                "version": "rfc9000",
                                "role": "server",
                            },
                        }
                    },
                }
            ],
        }
        config_path = tmp_path / "test_config.yaml"
        config_path.write_text(yaml.dump(config))
        return str(config_path)

    def test_raises_on_missing_file(self, manager):
        with pytest.raises(FileNotFoundError):
            manager.load_full_config("/nonexistent/path.yaml")

    def test_returns_global_and_experiment_tuple(self, manager, minimal_config_file):
        global_config, experiment_config = manager.load_full_config(minimal_config_file)

        from panther.config.core.models.experiment import ExperimentConfig
        from panther.config.core.models.global_config import GlobalConfig

        assert isinstance(global_config, GlobalConfig)
        assert isinstance(experiment_config, ExperimentConfig)

    def test_splits_global_sections(self, manager, minimal_config_file):
        """Global sections (like 'logging') go to GlobalConfig."""
        global_config, _ = manager.load_full_config(minimal_config_file)
        assert global_config.logging.level == "DEBUG"

    def test_splits_experiment_sections(self, manager, minimal_config_file):
        """Non-global sections (like 'tests') go to ExperimentConfig."""
        _, experiment_config = manager.load_full_config(minimal_config_file)
        assert len(experiment_config.tests) == 1
        assert experiment_config.tests[0].name == "test1"

    def test_cli_overrides_applied(self, manager, minimal_config_file):
        """CLI overrides should take precedence over YAML values."""
        global_config, _ = manager.load_full_config(
            minimal_config_file,
            cli_overrides={"logging.level": "ERROR"},
        )
        assert global_config.logging.level == "ERROR"

    def test_stores_configs_on_manager(self, manager, minimal_config_file):
        global_config, experiment_config = manager.load_full_config(minimal_config_file)
        assert manager.current_global_config is global_config
        assert manager.current_experiment_config is experiment_config

    def test_a_file_without_tests_raises_for_missing_tests(self, manager, tmp_path):
        """A file declaring no tests raises because ExperimentConfig requires them."""
        config_path = tmp_path / "no_tests.yaml"
        config_path.write_text("logging:\n  level: INFO\n")

        with pytest.raises(ValueError, match="At least one test"):
            manager.load_full_config(str(config_path))

    def test_an_unquoted_restart_policy_no_loads(self, manager, tmp_path):
        # Written by hand: yaml.dump would quote the string "no"
        config_path = tmp_path / "unquoted_no.yaml"
        config_path.write_text(
            "tests:\n"
            "  - name: test1\n"
            "    network_environment:\n"
            "      type: docker_compose\n"
            "    services:\n"
            "      server:\n"
            "        implementation:\n"
            "          name: picoquic\n"
            "          type: iut\n"
            "        protocol:\n"
            "          name: quic\n"
            "          version: rfc9000\n"
            "          role: server\n"
            "        restart_policy: no\n"
        )

        _, experiment_config = manager.load_full_config(str(config_path))

        assert experiment_config.tests[0].services["server"].restart_policy == "no"


class TestLoadGlobalConfig:
    """load_global_config builds and checks only the global sections."""

    @pytest.fixture
    def manager(self, tmp_path):
        manager = StubManager()
        manager.panther_dir = tmp_path
        manager.validators = [BusinessRulesValidator()]
        return manager

    def test_returns_the_global_config_load_full_config_builds(self, manager, tmp_path):
        config_path = _write_config(tmp_path, logging={"level": "DEBUG"})

        global_config = manager.load_global_config(config_path)
        full_global_config, _ = StubManager().load_full_config(config_path)

        assert global_config == full_global_config
        assert manager.current_global_config is global_config

    def test_refused_observer_value_fails_the_load(self, manager, tmp_path):
        config_path = _write_config(
            tmp_path, observers={"metrics": {"percentiles": [50, 150]}}
        )

        with pytest.raises(
            ValueError, match="each percentile must be from 0 to 100, got 150"
        ):
            manager.load_global_config(config_path)

    def test_raises_on_missing_file(self, manager):
        with pytest.raises(FileNotFoundError):
            manager.load_global_config("/nonexistent/path.yaml")

    def test_builds_no_experiment(self, manager, tmp_path):
        config_path = _write_config(tmp_path)

        with patch.object(
            ExperimentBuilder,
            "build",
            autospec=True,
            side_effect=ExperimentBuilder.build,
        ) as build:
            manager.load_global_config(config_path)

        assert build.call_count == 0
        assert manager.current_experiment_config is None

    def test_an_override_of_a_global_section_wins_over_the_file(
        self, manager, tmp_path
    ):
        config_path = _write_config(tmp_path, logging={"level": "INFO"})

        global_config = manager.load_global_config(
            config_path, cli_overrides={"logging.level": "DEBUG"}
        )

        assert global_config.logging.level == "DEBUG"

    def test_an_override_of_an_experiment_section_takes_no_effect(
        self, manager, tmp_path
    ):
        config_path = _write_config(tmp_path, logging={"level": "INFO"})

        overridden = manager.load_global_config(
            config_path, cli_overrides={"tests.0.name": "renamed"}
        )

        assert overridden == manager.load_global_config(config_path)

    def test_an_empty_mapping_gives_the_defaults(self, manager, tmp_path):
        config_path = tmp_path / "empty_mapping.yaml"
        config_path.write_text("{}\n")

        with patch.dict(os.environ):
            for name in OVERRIDES:
                os.environ.pop(name, None)
            assert manager.load_global_config(str(config_path)) == GlobalConfig()


#: The two loaders that read an experiment file through the same reader.
LOADERS = (
    pytest.param("load_full_config", id="full"),
    pytest.param("load_global_config", id="global"),
)

#: Those two, and the loader that builds only the experiment.
ALL_LOADERS = (
    *LOADERS,
    pytest.param("load_experiment_config", id="experiment"),
)

#: A malformed file's text, the error both loaders raise and its message.
MALFORMED_FILES = (
    pytest.param("", ValueError, "empty or contains only comments", id="empty"),
    pytest.param(
        "# no sections\n",
        ValueError,
        "empty or contains only comments",
        id="comments_only",
    ),
    pytest.param(
        "- tests: []\n",
        ValueError,
        "top level must be a mapping of sections, not list",
        id="list_top_level",
    ),
    pytest.param(
        "just text\n",
        ValueError,
        "top level must be a mapping of sections, not str",
        id="string_top_level",
    ),
    pytest.param(
        "0\n",
        ValueError,
        "top level must be a mapping of sections, not int",
        id="int_top_level",
    ),
    pytest.param(
        "false\n",
        ValueError,
        "top level must be a mapping of sections, not bool",
        id="false_top_level",
    ),
    pytest.param(
        "[]\n",
        ValueError,
        "top level must be a mapping of sections, not list",
        id="empty_list_top_level",
    ),
    pytest.param(
        "''\n",
        ValueError,
        "top level must be a mapping of sections, not str",
        id="empty_string_top_level",
    ),
    pytest.param(
        "tests: [unclosed\n", ValueError, "Invalid YAML syntax", id="invalid_yaml"
    ),
    pytest.param(
        "when: 2020-13-45\n",
        ValueError,
        "Invalid YAML syntax in configuration file",
        id="unbuildable_date",
    ),
    pytest.param(
        "when: !!bool maybe\n",
        RuntimeError,
        "Unexpected error reading configuration file",
        id="unknown_boolean",
    ),
)


class TestMalformedFileIsRefusedByName:
    """Both loaders refuse a malformed experiment file with an error naming it."""

    @pytest.mark.parametrize("loader", LOADERS)
    @pytest.mark.parametrize(("text", "error", "message"), MALFORMED_FILES)
    def test_a_malformed_file_is_refused_naming_it(
        self, tmp_path, loader, text, error, message
    ):
        config_path = tmp_path / "malformed.yaml"
        config_path.write_text(text)

        with pytest.raises(error, match=message) as raised:
            getattr(StubManager(), loader)(str(config_path))

        assert str(config_path) in str(raised.value)

    @pytest.mark.parametrize("loader", LOADERS)
    @pytest.mark.parametrize(
        ("text", "cause"),
        [
            pytest.param("tests: [unclosed\n", yaml.YAMLError, id="invalid_yaml"),
            pytest.param("when: 2020-13-45\n", ValueError, id="unbuildable_date"),
            pytest.param("when: !!bool maybe\n", KeyError, id="unknown_boolean"),
        ],
    )
    def test_the_read_error_is_the_refusals_cause(self, tmp_path, loader, text, cause):
        config_path = tmp_path / "malformed.yaml"
        config_path.write_text(text)

        with pytest.raises((ValueError, RuntimeError)) as raised:
            getattr(StubManager(), loader)(str(config_path))

        assert isinstance(raised.value.__cause__, cause)

    @pytest.mark.parametrize("loader", LOADERS)
    def test_a_directory_is_refused_as_not_a_file(self, tmp_path, loader):
        with pytest.raises(
            FileNotFoundError, match="Path exists but is not a file"
        ) as raised:
            getattr(StubManager(), loader)(str(tmp_path))

        assert str(tmp_path) in str(raised.value)

    def test_load_experiment_config_refuses_a_device(self):
        with pytest.raises(
            FileNotFoundError, match="Path exists but is not a file"
        ) as raised:
            StubManager().load_experiment_config(os.devnull)

        assert os.devnull in str(raised.value)

    def test_load_full_config_reads_a_device(self):
        # It is read, and found to be empty
        with pytest.raises(ValueError, match="empty or contains only comments"):
            StubManager().load_full_config(os.devnull)

    @pytest.mark.parametrize("loader", LOADERS)
    def test_an_unreadable_file_is_refused_naming_it(
        self, tmp_path, monkeypatch, loader
    ):
        config_path = _write_config(tmp_path)

        def refuse(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        # The loaders' module reads the file with the open it finds there
        monkeypatch.setattr(config_loading, "open", refuse, raising=False)

        with pytest.raises(
            PermissionError, match="Permission denied accessing configuration file"
        ) as raised:
            getattr(StubManager(), loader)(config_path)

        assert config_path in str(raised.value)
        assert isinstance(raised.value.__cause__, PermissionError)

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_a_file_removed_before_it_is_opened_is_not_found(
        self, tmp_path, monkeypatch, loader
    ):
        config_path = _write_config(tmp_path)

        def find_nothing(file, *args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", str(file))

        monkeypatch.setattr(config_loading, "open", find_nothing, raising=False)

        with pytest.raises(FileNotFoundError) as raised:
            getattr(StubManager(), loader)(config_path)

        assert config_path in str(raised.value)

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_a_file_in_a_folder_that_may_not_be_searched_is_refused_naming_it(
        self, tmp_path, loader
    ):
        folder = tmp_path / "locked"
        folder.mkdir()
        config_path = Path(_write_config(folder))
        folder.chmod(0)
        try:
            try:
                config_path.exists()
            except PermissionError:
                pass
            else:
                pytest.skip("this user, or this Python, does not meet the refusal")
            with pytest.raises(
                PermissionError, match="Permission denied accessing configuration file"
            ) as raised:
                getattr(StubManager(), loader)(str(config_path))
        finally:
            folder.chmod(0o700)

        assert str(config_path) in str(raised.value)
        assert isinstance(raised.value.__cause__, PermissionError)

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    @pytest.mark.parametrize(
        ("met", "error", "message"),
        [
            pytest.param(
                PermissionError(13, "Permission denied"),
                PermissionError,
                "Permission denied accessing configuration file",
                id="unsearchable_folder",
            ),
            pytest.param(
                OSError(63, "File name too long"),
                RuntimeError,
                "Unexpected error reading configuration file",
                id="long_name",
            ),
        ],
    )
    def test_a_path_that_cannot_be_checked_is_refused_naming_it(
        self, tmp_path, monkeypatch, loader, met, error, message
    ):
        config_path = _write_config(tmp_path)

        def refuse(path, **options):
            raise met

        with monkeypatch.context() as patched:
            # Needs neither a user a locked folder stops nor a limit on names
            patched.setattr(config_loading.Path, "exists", refuse)
            with pytest.raises(error, match=message) as raised:
                getattr(StubManager(), loader)(config_path)

        assert config_path in str(raised.value)
        assert raised.value.__cause__ is met

    @pytest.mark.parametrize("loader", LOADERS)
    def test_a_file_that_is_not_utf8_is_refused_naming_it(self, tmp_path, loader):
        config_path = tmp_path / "latin1.yaml"
        config_path.write_bytes("# caf\u00e9\ntests: []\n".encode("latin-1"))

        with pytest.raises(
            ValueError, match="Invalid YAML syntax in configuration file"
        ) as raised:
            getattr(StubManager(), loader)(str(config_path))

        assert str(config_path) in str(raised.value)
        assert isinstance(raised.value.__cause__, UnicodeDecodeError)

    @pytest.mark.parametrize("loader", LOADERS)
    def test_any_other_read_failure_raises_a_runtime_error(
        self, tmp_path, monkeypatch, loader
    ):
        config_path = _write_config(tmp_path)

        def fail(*args, **kwargs):
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(config_loading, "open", fail, raising=False)

        with pytest.raises(
            RuntimeError, match="Unexpected error reading configuration file"
        ) as raised:
            getattr(StubManager(), loader)(config_path)

        assert config_path in str(raised.value)
        assert isinstance(raised.value.__cause__, OSError)


#: A top-level key YAML does not read as text, and how the refusal names it.
KEYS_THAT_ARE_NOT_TEXT = (
    pytest.param("1", "1 (int)", id="number"),
    pytest.param("yes", "True (bool)", id="yes"),
    pytest.param("null", "None (NoneType)", id="null"),
    pytest.param("2020-01-02", "datetime.date(2020, 1, 2) (date)", id="date"),
)


class TestATopLevelKeyThatIsNotTextIsRefused:
    """Every loader names the key and the file."""

    @staticmethod
    def _write(tmp_path, key):
        """Write a config that loads but for the added top-level key."""
        config_path = Path(_write_config(tmp_path))
        config_path.write_text(f"{key}: x\n{config_path.read_text()}")
        return str(config_path)

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    @pytest.mark.parametrize(("key", "named"), KEYS_THAT_ARE_NOT_TEXT)
    def test_the_refusal_names_the_key_and_the_file(self, tmp_path, loader, key, named):
        config_path = self._write(tmp_path, key)

        with pytest.raises(ValueError) as raised:
            getattr(StubManager(), loader)(config_path)

        assert (
            "Configuration file's top-level keys must be text, not "
            f"{named}: {config_path}\n"
        ) in str(raised.value)

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_a_quoted_number_is_text(self, tmp_path, loader):
        assert getattr(StubManager(), loader)(self._write(tmp_path, "'1'"))


#: A malformed global section, an override whose path crosses it, and how the
#: refusal names the section and what it holds.
HIDDEN_SECTIONS = (
    pytest.param(
        {"docker": 5},
        "docker.force_build_docker_image",
        "'docker' must be a mapping, not int",
        id="number",
    ),
    pytest.param(
        {"docker": None},
        "docker.no_docker_cache",
        "'docker' must be a mapping, not null",
        id="null",
    ),
    pytest.param(
        {"docker": [1]},
        "docker.no_docker_cache",
        "'docker' must be a mapping, not list",
        id="list",
    ),
    pytest.param(
        {"paths": "outputs"},
        "paths.output_dir",
        "'paths' must be a mapping, not str",
        id="text",
    ),
    pytest.param(
        {"observers": None},
        "observers.metrics.enabled",
        "'observers' must be a mapping, not null",
        id="null_two_levels_up",
    ),
    pytest.param(
        {"observers": {"metrics": 5}},
        "observers.metrics.enabled",
        "'observers.metrics' must be a mapping, not int",
        id="number_in_a_section",
    ),
)

#: Each variable that sets a global value: its value here, and that path.
VARIABLES = (
    ("PANTHER_LOG_LEVEL", "debug", "logging.level"),
    ("PANTHER_OUTPUT_DIR", "/env/out", "paths.output_dir"),
    ("PANTHER_PLUGIN_DIR", "/env/plug", "paths.plugin_dir"),
    ("PANTHER_BUILD_IMAGES", "false", "docker.force_build_docker_image"),
    ("PANTHER_FAST_FAIL", "false", "fast_fail.enabled"),
    ("PANTHER_LOG_COLORS", "false", "logging.enable_colors"),
    ("PANTHER_METRICS_ENABLED", "true", "observers.metrics.enabled"),
)


class TestAnOverrideDoesNotHideAMalformedSection:
    """A section the build refuses stays refused when a value is set in it."""

    @pytest.fixture(autouse=True)
    def no_variables(self, monkeypatch):
        """Start with none of the variables that set a global value."""
        for name in OVERRIDES:
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize("loader", LOADERS)
    @pytest.mark.parametrize(("sections", "dot_key", "refusal"), HIDDEN_SECTIONS)
    def test_an_override_is_refused_naming_the_section_and_the_file(
        self, tmp_path, loader, sections, dot_key, refusal
    ):
        config_path = _write_config(tmp_path, **sections)
        load = getattr(StubManager(), loader)
        with pytest.raises(ValueError, match="Failed to build global configuration"):
            load(config_path)

        with pytest.raises(ValueError) as raised:
            load(config_path, cli_overrides={dot_key: True})

        assert str(raised.value) == (
            f"Configuration file's section {refusal}, for the override of "
            f"'{dot_key}' to apply: {config_path}"
        )

    @pytest.mark.parametrize("value", [5, None], ids=["number", "null"])
    @pytest.mark.parametrize(
        ("variable", "text", "dot_key"), VARIABLES, ids=[row[0] for row in VARIABLES]
    )
    def test_a_variable_is_refused_naming_the_section(
        self, tmp_path, monkeypatch, variable, text, dot_key, value
    ):
        section = dot_key.split(".")[0]
        config_path = _write_config(tmp_path, **{section: value})
        monkeypatch.setenv(variable, text)

        with pytest.raises(ValueError) as raised:
            StubManager().load_global_config(config_path)

        kind = "null" if value is None else "int"
        assert str(raised.value) == (
            f"Global configuration section '{section}' must be a mapping, not "
            f"{kind}, for {variable} to set '{dot_key}'"
        )

    def test_the_builder_records_the_refusal_as_its_error(self, monkeypatch):
        monkeypatch.setenv("PANTHER_METRICS_ENABLED", "true")
        builder = GlobalConfigBuilder()

        with pytest.raises(ValueError, match="'observers.metrics' must be") as raised:
            builder.build({"observers": {"metrics": 5}})

        assert builder.context.errors == [str(raised.value)]

    @pytest.mark.parametrize("loader", LOADERS)
    def test_an_override_is_refused_with_the_models_reason_for_a_malformed_list(
        self, tmp_path, loader
    ):
        config_path = _write_config(
            tmp_path, observers={"metrics": {"percentiles": ["high"]}}
        )
        dot_key = "observers.metrics.percentiles.x"

        with pytest.raises(ValueError) as raised:
            getattr(StubManager(), loader)(config_path, cli_overrides={dot_key: 1})

        # A list is what the field takes: its item is wrong
        message = str(raised.value)
        assert message.startswith(
            "Configuration file's 'observers.metrics.percentiles' must be valid "
            "(observers.metrics.percentiles.0"
        )
        assert "Input should be a valid integer" in message
        assert message.endswith(
            f"), for the override of '{dot_key}' to apply: {config_path}"
        )

    def test_a_variable_is_refused_with_the_models_reason_for_a_malformed_value(
        self, monkeypatch
    ):
        monkeypatch.setenv("PANTHER_BUILD_IMAGES", "false")

        with pytest.raises(ValueError) as raised:
            GlobalConfigBuilder().build(
                {"docker": UserDict({"no_docker_cache": "maybe"})}
            )

        message = str(raised.value)
        assert message.startswith(
            "Global configuration 'docker' must be valid (docker.no_docker_cache: "
            "Input should be a valid boolean"
        )
        assert message.endswith(
            "), for PANTHER_BUILD_IMAGES to set 'docker.force_build_docker_image'"
        )

    @pytest.mark.parametrize("by_variable", [False, True], ids=["override", "variable"])
    def test_a_null_that_switches_an_observer_off_is_still_overridden(
        self, tmp_path, monkeypatch, by_variable
    ):
        config_path = _write_config(tmp_path, observers={"metrics": None})
        load = StubManager().load_global_config
        assert load(config_path).observers.metrics is None

        if by_variable:
            monkeypatch.setenv("PANTHER_METRICS_ENABLED", "true")
            loaded = load(config_path)
        else:
            loaded = load(
                config_path, cli_overrides={"observers.metrics.enabled": True}
            )

        assert loaded.observers.metrics.enabled is True

    @pytest.mark.parametrize(
        ("sections", "dot_key", "value"),
        [
            pytest.param({}, "docker.no_docker_cache", True, id="no_section"),
            pytest.param(
                {"docker": {}}, "docker.no_docker_cache", True, id="empty_section"
            ),
            pytest.param(
                {"logging": {"feature_levels": None}},
                "logging.feature_levels.docker_compose",
                "DEBUG",
                id="null_the_model_reads_as_empty",
            ),
            pytest.param(
                {"observers": {"undeclared": 5}},
                "observers.undeclared.enabled",
                True,
                id="undeclared_key",
            ),
        ],
    )
    def test_an_override_that_hides_no_malformed_section_applies(
        self, tmp_path, sections, dot_key, value
    ):
        loaded = StubManager().load_global_config(
            _write_config(tmp_path, **sections), cli_overrides={dot_key: value}
        )

        for key in dot_key.split("."):
            loaded = loaded[key] if isinstance(loaded, dict) else getattr(loaded, key)
        assert loaded == value


class TestTheFileIsReadAsUtf8:
    """A configuration's text does not depend on the host's text encoding."""

    @pytest.fixture(autouse=True)
    def latin1_host(self, monkeypatch):
        """Make the loaders' open decode as Latin-1 unless told an encoding."""

        def latin1_open(file, mode="r", **options):
            return open(file, mode, **{"encoding": "latin-1", **options})

        monkeypatch.setattr(config_loading, "open", latin1_open, raising=False)

    @pytest.fixture
    def accented_config(self, tmp_path):
        """Write, as UTF-8, a config with an accented test name and folder."""
        config_path = _write_config(tmp_path, paths={"output_dir": "caf\u00e9"})
        with open(config_path, encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file)
        config["tests"][0]["name"] = "caf\u00e9"
        with open(config_path, "w", encoding="utf-8") as config_file:
            yaml.dump(config, config_file, allow_unicode=True)
        return config_path

    @pytest.mark.parametrize("loader", ["load_full_config", "load_experiment_config"])
    def test_an_accented_test_name_is_read(self, accented_config, loader):
        manager = StubManager()

        getattr(manager, loader)(accented_config)

        assert manager.current_experiment_config.tests[0].name == "caf\u00e9"

    @pytest.mark.parametrize("loader", LOADERS)
    def test_an_accented_global_value_is_read(self, accented_config, loader):
        manager = StubManager()

        getattr(manager, loader)(accented_config)

        assert manager.current_global_config.paths.output_dir == "caf\u00e9"


def _write_config(tmp_path, **global_sections):
    """Write a one-test experiment config with the given global sections."""
    config = {
        **global_sections,
        "tests": [
            {
                "name": "test1",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            }
        ],
    }
    config_path = tmp_path / "test_config.yaml"
    config_path.write_text(yaml.dump(config))
    return str(config_path)


class TestGlobalRulesOnLoad:
    """load_full_config runs the global business rules on the built GlobalConfig."""

    @pytest.fixture
    def manager(self, tmp_path):
        manager = StubManager()
        manager.panther_dir = tmp_path
        manager.validators = [BusinessRulesValidator()]
        return manager

    def test_empty_output_dir_fails_the_load(self, manager, tmp_path):
        config_path = _write_config(tmp_path, paths={"output_dir": ""})

        with pytest.raises(ValueError, match="paths.output_dir"):
            manager.load_full_config(config_path)

    def test_non_string_feature_level_fails_the_load(self, manager, tmp_path):
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"custom_feature": 10}}
        )

        with pytest.raises(ValueError, match="logging.feature_levels.custom_feature"):
            manager.load_full_config(config_path)

    def test_unknown_feature_level_fails_the_load(self, manager, tmp_path):
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"custom_feature": "LOUD"}}
        )

        with pytest.raises(ValueError, match="Invalid log level: LOUD"):
            manager.load_full_config(config_path)

    def test_trace_feature_level_loads(self, manager, tmp_path):
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"docker_operations": "TRACE"}}
        )

        global_config, _ = manager.load_full_config(config_path)

        assert global_config.logging.feature_levels.to_dict() == {
            "docker_operations": "TRACE"
        }

    @pytest.fixture
    def feature_level_warnings(self, monkeypatch):
        """Collect the load's WARNING messages that name a feature_levels key."""
        test_logger = logging.getLogger("test_load_full_config.feature_levels")
        monkeypatch.setattr(StubManager, "logger", property(lambda self: test_logger))
        records = RecordList()
        test_logger.addHandler(records)
        # An earlier test may leave the root logger above WARNING
        test_logger.setLevel(logging.WARNING)
        try:
            yield lambda: [
                record.getMessage()
                for record in records.records
                if record.levelno == logging.WARNING
                and "logging.feature_levels." in record.getMessage()
            ]
        finally:
            test_logger.removeHandler(records)
            test_logger.setLevel(logging.NOTSET)

    @pytest.fixture
    def own_feature_registry(self, monkeypatch):
        """Give the global check a fresh copy of the feature registry module.

        A test registers features in, or resets, its own registry, so the
        process-wide one that every logger reads is left as it is.
        """
        source = importlib.util.find_spec("panther.core.utils.feature_registry").origin
        spec = importlib.util.spec_from_file_location("own_feature_registry", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(
            "panther.config.core.mixins.validation_ops.feature_registry",
            module.feature_registry,
        )
        yield module
        # The copy's registry made a logger named after the copy: drop it
        copy_logger = logging.getLogger("own_feature_registry")
        for handler in list(copy_logger.handlers):
            copy_logger.removeHandler(handler)
            handler.close()
        logging.Logger.manager.loggerDict.pop("own_feature_registry", None)

    def test_a_feature_level_key_no_feature_has_is_warned(
        self, manager, tmp_path, feature_level_warnings
    ):
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"docker_build": "DEBUG"}}
        )

        manager.load_full_config(config_path)

        warned = feature_level_warnings()
        assert len(warned) == 1
        assert "logging.feature_levels.docker_build" in warned[0]

    def test_a_null_feature_level_key_no_feature_has_is_warned(
        self, manager, tmp_path, feature_level_warnings
    ):
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"docker_build": None}}
        )

        manager.load_full_config(config_path)

        warned = feature_level_warnings()
        assert len(warned) == 1
        assert (
            "'docker_build' names no logging feature, so its level is ignored"
            in warned[0]
        )

    def test_a_key_naming_a_feature_registered_at_run_time_is_warned(
        self, manager, tmp_path, feature_level_warnings, own_feature_registry
    ):
        own_feature_registry.register_feature(
            "run_time_probe_feature", ["run_time_probe_pattern"]
        )
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"run_time_probe_feature": "DEBUG"}}
        )

        manager.load_full_config(config_path)

        warned = feature_level_warnings()
        assert len(warned) == 1
        assert (
            "'run_time_probe_feature' names a logging feature registered at run "
            "time that feature_levels does not declare, so its level is ignored"
        ) in warned[0]

    def test_a_declared_key_is_not_warned_after_the_registry_is_reset(
        self, manager, tmp_path, feature_level_warnings, own_feature_registry
    ):
        own_feature_registry.feature_registry.reset()
        config_path = _write_config(
            tmp_path, logging={"feature_levels": {"docker_operations": "DEBUG"}}
        )

        manager.load_full_config(config_path)

        assert feature_level_warnings() == []

    def test_the_feature_levels_check_waits_for_a_registration_in_progress(
        self, manager, own_feature_registry
    ):
        """The check waits while a registration holds the registry's lock.

        The registration below holds the lock while register_feature reads its
        patterns, so the test also relies on register_feature reading them
        under the lock: a register_feature that reads them before taking it
        fails this test although features() still takes the lock.
        """
        global_config = GlobalConfig(
            logging={"feature_levels": {"docker_build": "DEBUG"}}
        )
        registering = threading.Event()
        release = threading.Event()

        def patterns():
            # register_feature reads its patterns while it holds the registry
            registering.set()
            release.wait(timeout=10)
            yield "run_time_probe_pattern"

        registration = threading.Thread(
            target=own_feature_registry.register_feature,
            args=("run_time_probe_feature", patterns()),
        )
        results = []
        check = threading.Thread(
            target=lambda: results.append(manager.validate_global_config(global_config))
        )

        registration.start()
        try:
            assert registering.wait(timeout=10)
            check.start()
            check.join(timeout=0.5)
            waited = check.is_alive()
        finally:
            release.set()
            registration.join(timeout=10)
            if check.ident is not None:
                check.join(timeout=10)

        assert waited
        assert "logging.feature_levels.docker_build" in [
            warning.field for warning in results[0].warnings
        ]

    def test_null_feature_levels_load_as_omitted_ones_do(self, manager, tmp_path):
        null_path = _write_config(tmp_path, logging={"feature_levels": None})
        omitted_dir = tmp_path / "omitted"
        omitted_dir.mkdir()
        omitted_path = _write_config(omitted_dir, logging={})

        null_config, _ = manager.load_full_config(null_path)
        omitted_config, _ = manager.load_full_config(omitted_path)

        assert null_config.logging.feature_levels == FeatureLogLevelsConfig()
        assert (
            null_config.logging.feature_levels == omitted_config.logging.feature_levels
        )

    def test_trace_global_and_declared_feature_levels_load(self, manager, tmp_path):
        config_path = _write_config(
            tmp_path,
            logging={"level": "TRACE", "feature_levels": {"service_managers": "TRACE"}},
        )

        global_config, _ = manager.load_full_config(config_path)

        assert global_config.logging.level == LoggingLevel.TRACE
        assert global_config.logging.feature_levels.service_managers == (
            LoggingLevel.TRACE
        )

    def test_trace_log_level_passes_the_global_rules(self, manager):
        global_config = GlobalConfig.model_construct(
            logging=LoggingConfig.model_construct(level="TRACE")
        )

        result = manager.validate_global_config(global_config)

        assert [e.field for e in result.errors] == []

    def test_missing_plugin_dir_is_logged_and_the_load_goes_on(
        self, manager, tmp_path, monkeypatch, caplog
    ):
        test_logger = logging.getLogger("test_load_full_config.global_rules")
        # PANTHER's logging setup stops new loggers propagating to caplog's handler.
        monkeypatch.setattr(test_logger, "propagate", True)
        monkeypatch.setattr(StubManager, "logger", property(lambda self: test_logger))
        config_path = _write_config(tmp_path, paths={"plugin_dir": "absent"})

        with caplog.at_level(logging.WARNING, logger=test_logger.name):
            global_config, _ = manager.load_full_config(config_path)

        assert global_config.paths.plugin_dir == "absent"
        assert f"Plugin directory not found: {tmp_path / 'absent'}" in caplog.text

    def test_plugin_dir_is_resolved_against_panther_dir(self, manager, tmp_path):
        (tmp_path / "plugs").mkdir()
        global_config = GlobalConfig(paths={"plugin_dir": "plugs"})

        result = manager.validate_global_config(global_config)

        assert [w.field for w in result.warnings] == []
        assert result.is_valid

    def test_non_string_log_level_is_an_error(self, manager):
        global_config = GlobalConfig.model_construct(
            logging=LoggingConfig.model_construct(level=10)
        )

        result = manager.validate_global_config(global_config)

        assert [e.field for e in result.errors] == ["logging.level"]


class TestAPipedConfigurationLoads:
    """A configuration fed through a pipe loads as the same text in a file does."""

    @pytest.fixture
    def config_path(self, tmp_path):
        return _write_config(tmp_path, logging={"level": "DEBUG"})

    @pytest.fixture
    def payload(self, config_path):
        with open(config_path) as config_file:
            return config_file.read()

    @pytest.mark.skipif(
        not hasattr(os, "mkfifo"), reason="the platform has no named pipes"
    )
    @pytest.mark.parametrize("loader", LOADERS)
    def test_a_named_pipe_loads(self, tmp_path, config_path, payload, loader):
        pipe_path = tmp_path / "config.fifo"
        os.mkfifo(pipe_path)
        outcome = {}

        def feed():
            try:
                with open(pipe_path, "w") as pipe:
                    pipe.write(payload)
            except OSError:
                # The reader closed the pipe early: the loader's outcome says why
                pass

        def load():
            try:
                outcome["loaded"] = getattr(StubManager(), loader)(str(pipe_path))
            except Exception as error:
                outcome["error"] = error

        # Daemon threads: one left blocked on the pipe never holds the run
        writer = threading.Thread(target=feed, daemon=True)
        loading = threading.Thread(target=load, daemon=True)
        writer.start()
        loading.start()
        try:
            loading.join(timeout=60)
            assert not loading.is_alive(), "the loader is still waiting on the pipe"
        finally:
            # A loader that refuses the path never opens the pipe, which leaves
            # the writer waiting for a reader: be that reader
            read_end = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)
            writer.join(timeout=10)
            os.close(read_end)

        if "error" in outcome:
            raise outcome["error"]
        assert outcome["loaded"] == getattr(StubManager(), loader)(config_path)

    @pytest.mark.skipif(
        not os.path.isdir("/dev/fd"), reason="the platform has no /dev/fd"
    )
    def test_a_process_substitution_loads(self, config_path, payload):
        read_end, write_end = os.pipe()
        try:
            # The payload is smaller than the pipe's buffer, so no write waits
            with os.fdopen(write_end, "w") as pipe:
                pipe.write(payload)
            loaded = StubManager().load_full_config(f"/dev/fd/{read_end}")
        finally:
            os.close(read_end)

        assert loaded == StubManager().load_full_config(config_path)


class TestDefaultsStayOutOfTheCallersDict:
    """The defaults go into the loaded config, not into the dict the caller gave."""

    def test_one_dict_loads_with_each_calls_own_defaults(self, tmp_path):
        with open(_write_config(tmp_path)) as config_file:
            source = yaml.safe_load(config_file)
        manager = StubManager()

        names = [
            manager.load_experiment_config(
                source, defaults={"metadata": {"name": name}}
            ).metadata.name
            for name in ("first", "second")
        ]

        assert names == ["first", "second"]
        assert list(source) == ["tests"]

    def test_a_section_the_source_sets_wins_over_the_default(self, tmp_path):
        loaded = StubManager().load_experiment_config(
            _write_config(tmp_path, metadata={"name": "the file's"}),
            defaults={"metadata": {"name": "the default"}},
        )

        assert loaded.metadata.name == "the file's"


def _add_client(config_path):
    """Give the config's server a client, which the business rules ask for."""
    with open(config_path) as config_file:
        config = yaml.safe_load(config_file)
    config["tests"][0]["services"]["client"] = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "server",
        },
    }
    with open(config_path, "w") as config_file:
        yaml.dump(config, config_file)


class TestAnUnknownSectionIsWarned:
    """A top-level section no model declares is named in one WARNING per load."""

    #: The start of the line a config with the misspelt section logs.
    WARNING_START = "Unknown field(s) in experiment config: ['observerz']."

    @pytest.fixture
    def unknown_sections(self):
        """Collect the unknown-section warnings of the 'panther.config' logger.

        PANTHER's logging setup can turn the logger's propagation off, so the
        records are read from a handler of its own; the logger's level and
        disabled flag are put back afterwards.
        """
        logger = logging.getLogger("panther.config")
        records = RecordList()
        saved_level, saved_disabled = logger.level, logger.disabled
        logger.setLevel(logging.DEBUG)
        logger.disabled = False
        logger.addHandler(records)
        try:
            yield lambda: [
                record.getMessage()
                for record in records.records
                if record.levelno == logging.WARNING
                and "in experiment config:" in record.getMessage()
            ]
        finally:
            logger.removeHandler(records)
            logger.setLevel(saved_level)
            logger.disabled = saved_disabled

    @pytest.fixture
    def misspelt(self, tmp_path):
        """Write a config whose observers section is misspelt."""
        return _write_config(tmp_path, observerz={"metrics": {"enabled": True}})

    @pytest.fixture
    def own_singletons(self, tmp_path, monkeypatch):
        """Run an entry point with its own HOME, plugin manager and Docker builder.

        The caller's overrides of global settings are cleared too.
        """
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
        for name in OVERRIDES:
            monkeypatch.delenv(name, raising=False)
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()
        yield
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()

    @pytest.fixture
    def experiment_manager(self):
        """Stand in for the experiment manager, whose run passes one test."""
        with patch.object(experiment_manager_module, "ExperimentManager") as mocked:
            manager = mocked.return_value.__enter__.return_value
            manager.run_tests.return_value = True
            manager.passed_test_count = 1
            manager.failed_test_count = 0
            yield mocked

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_the_warning_names_the_section_and_the_valid_ones(
        self, misspelt, unknown_sections, loader
    ):
        getattr(StubManager(), loader)(misspelt)

        valid = sorted({*GlobalConfig.model_fields, *ExperimentConfig.model_fields})
        assert unknown_sections() == [
            f"{self.WARNING_START} Check for typos. Valid fields: {valid}"
        ]

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_declared_sections_are_not_warned(self, tmp_path, unknown_sections, loader):
        config_path = _write_config(
            tmp_path, logging={"level": "INFO"}, metadata={"name": "declared"}
        )

        getattr(StubManager(), loader)(config_path)

        assert unknown_sections() == []

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_a_repeated_load_warns_again(self, misspelt, unknown_sections, loader):
        manager = StubManager()

        getattr(manager, loader)(misspelt)
        getattr(manager, loader)(misspelt)
        assert len(unknown_sections()) == 2

        getattr(StubManager(), loader)(misspelt)
        assert len(unknown_sections()) == 3

    def test_a_dict_source_is_warned(self, misspelt, unknown_sections):
        with open(misspelt) as config_file:
            source = yaml.safe_load(config_file)

        StubManager().load_experiment_config(source)

        assert [line[: len(self.WARNING_START)] for line in unknown_sections()] == [
            self.WARNING_START
        ]

    def test_a_refused_port_conflict_still_names_the_section(
        self, misspelt, unknown_sections
    ):
        with open(misspelt) as config_file:
            source = yaml.safe_load(config_file)
        source["tests"][0]["services"]["server"]["ports"] = ["4443:4443", "4443:4444"]

        with pytest.raises(ConfigurationError, match="Port validation failed"):
            StubManager().load_experiment_config(source)

        assert len(unknown_sections()) == 1

    def test_an_override_of_an_unknown_section_is_not_warned(
        self, tmp_path, unknown_sections
    ):
        StubManager().load_full_config(
            _write_config(tmp_path), cli_overrides={"observerz.metrics.enabled": True}
        )

        assert unknown_sections() == []

    @pytest.mark.parametrize("loader", ALL_LOADERS)
    def test_a_file_refused_for_a_key_that_is_not_text_is_still_warned(
        self, tmp_path, unknown_sections, loader
    ):
        config_path = tmp_path / "int_key.yaml"
        config_path.write_text("1: x\nobserverz: {}\ntests: []\n")

        with pytest.raises(ValueError, match="top-level keys must be text"):
            getattr(StubManager(), loader)(str(config_path))

        assert [line[: len(self.WARNING_START)] for line in unknown_sections()] == [
            self.WARNING_START
        ]

    def test_the_global_load_after_the_experiment_load_does_not_repeat_it(
        self, misspelt, unknown_sections
    ):
        manager = StubManager()

        manager.load_experiment_config(misspelt)
        manager.load_global_config(misspelt)
        assert len(unknown_sections()) == 1

        # Only the global load next to the experiment load is spared
        manager.load_global_config(misspelt)
        assert len(unknown_sections()) == 2

    def test_the_global_load_of_another_manager_warns(self, misspelt, unknown_sections):
        StubManager().load_experiment_config(misspelt)
        StubManager().load_global_config(misspelt)

        assert len(unknown_sections()) == 2

    def test_the_global_load_of_another_file_warns(
        self, tmp_path, misspelt, unknown_sections
    ):
        other_folder = tmp_path / "other"
        other_folder.mkdir()
        other = _write_config(other_folder, observerz={})
        manager = StubManager()

        manager.load_experiment_config(misspelt)
        manager.load_global_config(other)

        assert len(unknown_sections()) == 2

    @pytest.mark.parametrize(
        ("loader", "file_name"),
        [
            ("load_experiment_config", "empty.yaml"),
            ("load_experiment_config", "missing.yaml"),
            ("load_full_config", "test_config.yaml"),
            ("load_full_config", "empty.yaml"),
            ("load_global_config", "declared.yaml"),
            ("load_global_config", "empty.yaml"),
        ],
    )
    def test_a_load_in_between_makes_the_global_load_warn_again(
        self, tmp_path, misspelt, unknown_sections, loader, file_name
    ):
        (tmp_path / "empty.yaml").write_text("")
        (tmp_path / "declared.yaml").write_text("logging: {level: INFO}\n")
        manager = StubManager()

        manager.load_experiment_config(misspelt)
        with contextlib.suppress(ValueError, FileNotFoundError):
            getattr(manager, loader)(str(tmp_path / file_name))
        before = len(unknown_sections())
        manager.load_global_config(misspelt)

        assert len(unknown_sections()) == before + 1

    def test_a_dict_load_in_between_makes_the_global_load_warn_again(
        self, misspelt, unknown_sections
    ):
        with open(misspelt) as config_file:
            declared = yaml.safe_load(config_file)
        del declared["observerz"]
        manager = StubManager()

        manager.load_experiment_config(misspelt)
        manager.load_experiment_config(declared)
        manager.load_global_config(misspelt)

        assert len(unknown_sections()) == 2

    def test_the_global_load_warns_when_the_file_gained_an_unknown_section(
        self, tmp_path, misspelt, unknown_sections
    ):
        manager = StubManager()

        manager.load_experiment_config(misspelt)
        _write_config(tmp_path, observerz={}, pathz={})
        manager.load_global_config(misspelt)

        warnings = unknown_sections()
        assert len(warnings) == 2
        assert "['observerz', 'pathz']" in warnings[1]

    @pytest.mark.parametrize(("first", "second"), [(Path, str), (str, Path)])
    def test_a_path_and_its_text_are_one_file(
        self, misspelt, unknown_sections, first, second
    ):
        manager = StubManager()

        manager.load_experiment_config(first(misspelt))
        manager.load_global_config(second(misspelt))

        assert len(unknown_sections()) == 1

    def test_a_defaults_key_does_not_make_the_global_load_repeat_the_files(
        self, misspelt, unknown_sections
    ):
        manager = StubManager()

        manager.load_experiment_config(misspelt, defaults={"metricz": {}})
        manager.load_global_config(misspelt)

        warnings = unknown_sections()
        assert len(warnings) == 1, warnings
        assert "['observerz', 'metricz']" in warnings[0]

    def test_a_source_that_only_acts_as_a_mapping_is_not_warned_with_defaults(
        self, misspelt, unknown_sections
    ):
        class ActsAsMapping:
            """A dict's methods, on an object that is no Mapping."""

            def __init__(self, values):
                self.keys, self.get = values.keys, values.get
                self.values = values

            def __getitem__(self, key):
                return self.values[key]

            def __setitem__(self, key, value):
                self.values[key] = value

            def __iter__(self):
                return iter(self.values)

        with open(misspelt) as config_file:
            source = yaml.safe_load(config_file)
        defaults = {"metadata": {"name": "from defaults"}}

        loaded = StubManager().load_experiment_config(
            ActsAsMapping(source), defaults=defaults
        )

        assert loaded.metadata.name == "from defaults"
        assert "metadata" not in source
        assert unknown_sections() == []
        # The dict itself shows that the warning is seen here when it is logged
        StubManager().load_experiment_config(source, defaults=defaults)
        assert len(unknown_sections()) == 1

    def test_config_validate_warns_once(
        self, misspelt, unknown_sections, own_singletons
    ):
        _add_client(misspelt)

        result = CliRunner().invoke(validate, ["--config", misspelt], obj={})

        assert result.exit_code == 0, result.output
        assert len(unknown_sections()) == 1

    def test_panther_run_warns_once(
        self, tmp_path, misspelt, unknown_sections, own_singletons, experiment_manager
    ):
        result = CliRunner().invoke(
            run,
            ["--config", misspelt, "--output-dir", str(tmp_path / "outputs")],
            obj={},
        )

        assert result.exit_code == 0, result.output
        experiment_manager.assert_called_once()
        assert len(unknown_sections()) == 1

    def test_each_web_run_warns_once(
        self,
        tmp_path,
        monkeypatch,
        unknown_sections,
        own_singletons,
        experiment_manager,
    ):
        # Every web run of a process loads through one configuration manager
        shared = config_manager.ConfigurationManager()
        monkeypatch.setattr(config_manager, "get_config_manager", lambda: shared)
        # Before NiceGUI's app starts, a real timer would leave a startup handler
        # on it for the rest of the process. An install without the optional web
        # extra has no timer to replace
        if importlib.util.find_spec("nicegui") is not None:
            monkeypatch.setattr("nicegui.app.timer", MagicMock())
        config_path = _write_config(
            tmp_path,
            paths={"output_dir": str(tmp_path / "outputs")},
            observerz={"metrics": {"enabled": True}},
        )
        _add_client(config_path)
        service = ExperimentService()
        # The saved observer state would land in the working folder's .nicegui
        monkeypatch.setattr(service, "_save_observer_state", MagicMock())

        for runs in (1, 2):
            asyncio.run(service.run_experiment(config_path))

            assert service.status == "Completed"
            assert len(unknown_sections()) == runs
