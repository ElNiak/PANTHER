"""Configuration loading mixin for ConfigurationManager."""

import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, Union

import yaml

from panther.core.exceptions.experiment_exceptions import ConfigurationError
from panther.core.utils.logging_mixin import LoggerMixin

if TYPE_CHECKING:
    from ..components.validators import ValidationResult
    from ..models import ExperimentConfig, GlobalConfig


class ConfigLoadingMixin(LoggerMixin):
    """Handles configuration loading from various sources."""

    def __init__(self, *args: Any, **kwargs: Any):
        """Start with no timed load.

        Args:
            *args: Passed on to the next class in the MRO.
            **kwargs: Passed on to the next class in the MRO.
        """
        super().__init__(*args, **kwargs)
        # Seconds each successful load_full_config took, in order
        self.config_load_durations: List[float] = []
        # The unknown sections of the file load_experiment_config last warned
        # about, by its path as given: a load_global_config of the same path
        # right after it, as panther config validate runs, does not repeat the
        # warning. Every load empties it
        self._warned_sections: Dict[Path, List[str]] = {}

    def load_and_validate_experiment_config(self) -> "ExperimentConfig":
        """Load and validate experiment configuration.

        Returns:
            Validated ExperimentConfig instance

        Raises:
            ValueError: If no experiment file is specified (an empty
                value); or, as load_experiment_config raises it, if the file
                is empty or holds only comments, if its top level is not a
                mapping of sections or has a key that is not text, if YAML
                refuses it (invalid syntax, an unknown tag, a key that is a
                list), it is not UTF-8, or it holds a value whose construction
                raises a ValueError, such as an impossible date, or if the
                build refuses the configuration
            TypeError: If experiment_file is neither path text, a Path nor a
                mapping (an object with keys and item access counts as one)
            FileNotFoundError: If the experiment file does not exist or is not
                a file
            PermissionError: If the experiment file cannot be read for lack of
                permission
            RuntimeError: If reading the experiment file fails in any other
                way, such as an input/output error or a ``!!bool`` tag on text
                that is no boolean; the error it wraps is its cause
            ConfigurationError: If the early port check or the business rules
                find errors; its context carries them
            ConfigurationException: If a test declares execution environments
                its network environment cannot apply; it is not a ValueError
        """
        if not hasattr(self, "experiment_file") or not self.experiment_file:
            raise ValueError("No experiment configuration file specified")

        return self.load_experiment_config(
            self.experiment_file,
            validate=True,
            auto_fix=getattr(self, "auto_fix_configs", True),
        )

    def load_experiment_config(
        self,
        source: Union[str, Path, Dict[str, Any]],
        defaults: Optional[Dict[str, Any]] = None,
        validate: bool = True,
        auto_fix: bool = True,
    ) -> "ExperimentConfig":
        """Load experiment configuration from various sources.

        A top-level text key that names no section (no GlobalConfig or
        ExperimentConfig field) is not refused: one WARNING names every such
        key and the valid ones, and the load goes on.

        Args:
            source: Configuration source (file path or dict). A dict is not
                modified.
            defaults: Default values to apply
            validate: Whether to validate the configuration
            auto_fix: Whether to auto-fix configuration issues

        Returns:
            Loaded ExperimentConfig instance

        Raises:
            FileNotFoundError: If the source file does not exist or is not a
                file.
            PermissionError: If the source file cannot be read for lack of
                permission.
            TypeError: If the source is neither path text, a Path nor a
                mapping (an object with keys and item access counts as one);
                its message names the source's type.
            ValueError: If the source file is empty or holds only comments, or
                its top level is not a mapping of sections or has a key that is
                not text. Also if YAML refuses it (invalid syntax, an unknown
                tag, a key that is a list), it is not UTF-8, or it holds a value
                whose construction raises a ValueError, such as an impossible
                date; the error met is then its cause. Also
                if the build refuses the configuration: a test or the
                experiment fails validation (a pydantic ValidationError is a
                ValueError), an implementation or protocol has no name, the
                service's config class refuses its body, its protocol's schema
                refuses a parameter, or, with auto_fix set, a service has no
                implementation or protocol, which is this ValueError, not a
                ConfigurationError. A refused service's message names its test
                and the service.
            RuntimeError: If reading the source file fails in any other way,
                such as an input/output error or a ``!!bool`` tag on text that
                is no boolean; the error it wraps is its cause.
            ConfigurationError: If validate is set and the early port check or
                the business rules find errors. Its message lists them, and its
                context holds them under "errors" with the failing "stage"
                ("early_port" or "business_rules").
            ConfigurationException: If a test declares execution environments
                its network environment cannot apply, whether or not validate
                is set. It is not a ValueError.
        """
        self.logger.info(f"Loading experiment configuration from {source}")
        self._warned_sections = {}

        from ..components.builders import acts_as_mapping

        # Load raw configuration
        if isinstance(source, (str, Path)):
            source_path = Path(source)
            config_dict = self._read_config_file(
                source_path,
                not_found=lambda: (
                    f"Experiment configuration file not found: {source_path}\n"
                    "Current working directory: "
                    f"{self._path_or_unavailable(Path.cwd)}\n"
                    "Resolved path: "
                    f"{self._path_or_unavailable(source_path.resolve)}"
                ),
                loads_pipes=False,
            )
        elif acts_as_mapping(source):
            config_dict = source
        else:
            raise TypeError(
                "Configuration source must be a file path (str or Path) or a "
                f"mapping, not {type(source).__name__}"
            )

        # Apply defaults, to a copy: a dict source is the caller's own
        given = config_dict
        if defaults:
            config_dict = dict(given)
            for key, value in defaults.items():
                if key not in config_dict:
                    config_dict[key] = value

        # A source that only acts as a mapping is not checked for unknown sections
        if isinstance(given, Mapping):
            self._warn_unknown_sections(config_dict)
            if isinstance(source, (str, Path)):
                # Without the defaults' keys, which load_global_config never sees
                from ..components.validators import find_unknown_sections

                self._warned_sections = {Path(source): find_unknown_sections(given)[0]}
                self._refuse_keys_that_are_not_text(given, source_path)

        # Early port conflict validation before instantiation
        early_validation_result = self._validate_ports_early(config_dict)
        if not early_validation_result.is_valid and validate:
            # Log early validation errors
            for error in early_validation_result.errors:
                self.logger.error(f"Early port validation error: {error}")

            # Raise exception for early validation failures
            if early_validation_result.errors:
                raise self._configuration_error(
                    "Port validation failed before config instantiation",
                    early_validation_result.errors,
                    "early_port",
                )

        # Create ExperimentConfig instance using builder to extract plugin configs
        from ..components.builders import ExperimentBuilder

        # Use builder to properly extract plugin configurations
        builder = ExperimentBuilder(plugin_dir=getattr(self, "panther_dir", None))
        experiment_config = builder.build(config_dict, auto_fix=auto_fix)

        # Validate if requested
        if validate:
            # Pydantic automatically validates during instantiation
            self.logger.debug("Pydantic validation completed successfully")

            # Run business rules validation if available
            if hasattr(self, "validate_experiment_config"):
                validation_result = self.validate_experiment_config(experiment_config)
                if not validation_result.is_valid:
                    # Log errors and warnings
                    for error in validation_result.errors:
                        self.logger.error(f"Validation error: {error}")
                    for warning in validation_result.warnings:
                        self.logger.warning(f"Validation warning: {warning}")

                    # Raise exception if there are errors (not just warnings)
                    if validation_result.errors:
                        raise self._configuration_error(
                            "Configuration validation failed",
                            validation_result.errors,
                            "business_rules",
                        )
                else:
                    self.logger.debug(
                        "Business rules validation completed successfully"
                    )

        # Store as current experiment config
        self.current_experiment_config = experiment_config

        return experiment_config

    def load_full_config(
        self,
        yaml_path: str,
        cli_overrides: Optional[Dict[str, Any]] = None,
    ) -> Tuple["GlobalConfig", "ExperimentConfig"]:
        """Single entry point: YAML -> split global/experiment -> validate -> return.

        Pipeline:
        1. Load YAML via yaml.safe_load
        2. Split into global sections (GlobalConfig fields) vs test sections;
           a top-level key of the file that names no section is warned
        3. Apply cli_overrides with CLI > YAML > defaults precedence
        4. Build GlobalConfig via GlobalConfigBuilder and check its business
           rules (errors raise, warnings are logged)
        5. Build ExperimentConfig via ExperimentBuilder
        6. Check the experiment's business rules: each error is logged as
           one warning, and the load goes on
        7. Return (GlobalConfig, ExperimentConfig)

        Step 6 logs none of the rules' own warnings, and no step checks that
        the plugins the experiment names exist and are of the right type:
        panther run checks that after the load. load_experiment_config refuses
        a broken rule, or a plugin that is missing or of the wrong type, when
        it validates.

        A successful load appends its duration, in seconds, to
        config_load_durations; a refused load appends nothing. panther run
        records these durations on its metrics collector.

        Args:
            yaml_path: Path to the experiment YAML file.
            cli_overrides: Optional dot-notation overrides (CLI > YAML > defaults).

        Returns:
            Tuple of (GlobalConfig, ExperimentConfig).

        Raises:
            FileNotFoundError: If yaml_path does not exist or is a directory.
            PermissionError: If the file cannot be read for lack of
                permission; the error it wraps is its cause.
            ValueError: If the file is empty or holds only comments, or its
                top level is not a mapping of sections or has a key that is not
                text. Also if YAML refuses it (invalid syntax, an unknown tag, a
                key that is a list), it is not UTF-8, or it holds a value whose
                construction raises a ValueError, such as an impossible date;
                the error met is then its cause. Also if an override sets a
                value in a global section that is malformed. The message names
                the file. Also if the global sections or the experiment fail to
                build, or the global business rules find errors.
            RuntimeError: If reading the file fails in any other way, such as
                an input/output error or a ``!!bool`` tag on text that is no
                boolean; the error it wraps is its cause.
            ConfigurationException: If a test declares execution environments
                its network environment cannot apply. It is not a ValueError.
        """
        from ..components.builders import ExperimentBuilder

        self._warned_sections = {}
        started = time.perf_counter()
        global_sections, experiment_sections = self._read_split_sections(
            yaml_path, cli_overrides
        )

        # 4. Build GlobalConfig
        global_config = self._build_checked_global_config(global_sections)

        # 5. Build ExperimentConfig
        experiment_builder = ExperimentBuilder(
            plugin_dir=getattr(self, "panther_dir", None)
        )
        experiment_config = experiment_builder.build(experiment_sections, auto_fix=True)

        # 6. Warn about each business rule the experiment breaks
        for validator in getattr(self, "validators", []):
            if hasattr(validator, "validate_experiment"):
                result = validator.validate_experiment(experiment_config)
                for error in result.errors:
                    self.logger.warning(f"{error.field}: {error.message}")

        # Store references
        self.current_global_config = global_config
        self.current_experiment_config = experiment_config

        self.config_load_durations.append(time.perf_counter() - started)
        return global_config, experiment_config

    def load_global_config(
        self,
        yaml_path: str,
        cli_overrides: Optional[Dict[str, Any]] = None,
    ) -> "GlobalConfig":
        """Build and check only the global sections of an experiment YAML file.

        Runs steps 1-4 of load_full_config: the experiment sections are split
        off and not built. So only an override whose top-level key names a
        global section (a GlobalConfig field, such as ``logging``) takes
        effect; any other override is applied to the experiment sections and
        discarded with them.

        A top-level key of the file that names no section is warned, unless
        this manager's load just before was a load_experiment_config that was
        given the same path and warned about the same keys. The path is
        compared as given: a relative and an absolute path of one file differ.

        Args:
            yaml_path: Path to the experiment YAML file.
            cli_overrides: Optional dot-notation overrides (CLI > YAML >
                defaults). Only overrides of global sections take effect.

        Returns:
            The checked GlobalConfig, also stored as current_global_config.

        Raises:
            FileNotFoundError: If yaml_path does not exist or is a directory.
            PermissionError: If the file cannot be read for lack of
                permission.
            ValueError: If the file is empty or holds only comments, or its
                top level is not a mapping of sections or has a key that is not
                text; an empty mapping gives the defaults. Also if YAML refuses
                it (invalid syntax, an unknown tag, a key that is a list), it is
                not UTF-8, or it holds a value whose construction raises a
                ValueError, such as an impossible date. Also if an override sets
                a value in a global section that is malformed. The message names
                the file. Also if the global sections fail to build or their
                business rules find errors.
            RuntimeError: If reading the file fails in any other way, such as
                an input/output error or a ``!!bool`` tag on text that is no
                boolean; the error it wraps is its cause.
        """
        warned_sections, self._warned_sections = self._warned_sections, {}
        global_sections, _ = self._read_split_sections(
            yaml_path,
            cli_overrides,
            warned=warned_sections.get(Path(yaml_path)),
        )
        global_config = self._build_checked_global_config(global_sections)
        self.current_global_config = global_config
        return global_config

    @staticmethod
    def _path_or_unavailable(read_path: Callable[[], Path]) -> str:
        """Return a path's text for a message, or a stand-in if it is gone.

        Args:
            read_path: Reads the path. Path.cwd, for one, raises an OSError
                when the working folder was removed.

        Returns:
            The path's text, or ``<unavailable>`` if reading it raises an
            OSError.
        """
        try:
            return str(read_path())
        except OSError:
            return "<unavailable>"

    @staticmethod
    def _read_config_file(
        source_path: Path, not_found: Callable[[], str], loads_pipes: bool
    ) -> Mapping:
        """Read a configuration file's top-level mapping of sections.

        Every loader reads its file here, so one malformed file gives the same
        error from each. Only the two differences below are the caller's.

        Args:
            source_path: The configuration file.
            not_found: Gives the message for a path where nothing exists. An
                error it raises is reported as a RuntimeError, as when
                load_experiment_config cannot resolve a path that is a loop
                of links.
            loads_pipes: Whether anything but a directory is read, such as a
                named pipe or a process substitution; otherwise only a file is.

        Returns:
            The file's top-level mapping.

        Raises:
            FileNotFoundError: If the path does not exist, or is not a file (a
                directory, when loads_pipes is set).
            PermissionError: If the file cannot be read for lack of
                permission; the error it wraps is its cause.
            ValueError: If the file is empty or holds only comments, or its
                top level is not a mapping of sections. Also if YAML refuses it
                (invalid syntax, an unknown tag, a key that is a list), it is
                not UTF-8, or it holds a value whose construction raises a
                ValueError, such as an impossible date; the error met is then
                its cause. The message names the file.
            RuntimeError: If reading the file fails in any other way, such as
                an input/output error or a ``!!bool`` tag on text that is no
                boolean; the error it wraps is its cause.
        """
        load_error: Optional[Exception] = None
        try:
            if not source_path.exists():
                raise FileNotFoundError(not_found())

            if source_path.is_dir() or not (loads_pipes or source_path.is_file()):
                error_msg = (
                    f"Path exists but is not a file: {source_path}\n"
                    f"Please specify a valid experiment configuration file."
                )
                raise FileNotFoundError(error_msg)

            with open(source_path, "r", encoding="utf-8") as f:
                try:
                    config = yaml.safe_load(f)
                except (yaml.YAMLError, ValueError) as e:
                    # Bytes that are not UTF-8 and an impossible date
                    # are ValueErrors. Caught here, not below: the path
                    # checks above can raise a ValueError too
                    load_error = e

        except FileNotFoundError:
            # A missing file, one removed after the check above, or a path that
            # is not a file, reaches the caller as the FileNotFoundError the
            # Raises section names
            raise
        except PermissionError as e:
            error_msg = (
                f"Permission denied accessing configuration file: {source_path}\n"
                f"Please check file permissions."
            )
            raise PermissionError(error_msg) from e
        except Exception as e:
            error_msg = (
                f"Unexpected error reading configuration file: {source_path}\n"
                f"Error: {e}"
            )
            raise RuntimeError(error_msg) from e

        # Checked after the read, so that these ValueErrors are not wrapped
        # in the RuntimeError above
        if load_error is not None:
            error_msg = (
                f"Invalid YAML syntax in configuration file: {source_path}\n"
                f"YAML error: {load_error}\n"
                f"Please check the file syntax and format."
            )
            raise ValueError(error_msg) from load_error
        if config is None:
            error_msg = (
                "Configuration file is empty or contains only comments: "
                f"{source_path}\n"
                f"Please ensure the file contains valid YAML configuration."
            )
            raise ValueError(error_msg)
        if not isinstance(config, Mapping):
            raise ValueError(
                "Configuration file's top level must be a mapping of "
                f"sections, not {type(config).__name__}: {source_path}"
            )
        return config

    @staticmethod
    def _warn_unknown_sections(
        config: Mapping, warned: Optional[List[str]] = None
    ) -> None:
        """Warn about the top-level text keys that no config model declares.

        A key that is not text is not reported here: the loaders refuse a
        file that has one, after this warning, and the experiment build refuses
        one in a mapping given to load_experiment_config.

        Args:
            config: The configuration's top-level mapping.
            warned: The unknown keys already warned about for this file; when
                they are the ones found, no line is logged.
        """
        from ..components.validators import find_unknown_sections

        unknown, warning = find_unknown_sections(config)
        if unknown and unknown != warned:
            logging.getLogger("panther.config").warning(warning)

    @staticmethod
    def _refuse_keys_that_are_not_text(config: Mapping, source_path: Path) -> None:
        """Refuse a configuration file whose top level has a key that is not text.

        Args:
            config: The file's top-level mapping.
            source_path: The file, for the message.

        Raises:
            ValueError: If a key is not text, such as a number, or the true that
                YAML reads an unquoted ``yes`` as. The message names each such
                key and the file.
        """
        refused = [
            f"{key!r} ({type(key).__name__})"
            for key in config
            if not isinstance(key, str)
        ]
        if refused:
            raise ValueError(
                "Configuration file's top-level keys must be text, not "
                f"{', '.join(refused)}: {source_path}\n"
                "Please check the section names. YAML reads an unquoted yes or no "
                "as true or false."
            )

    @classmethod
    def _read_split_sections(
        cls,
        yaml_path: str,
        cli_overrides: Optional[Dict[str, Any]],
        warned: Optional[List[str]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Read an experiment YAML file into its global and experiment sections.

        A top-level text key of the file that names no section is warned and
        goes to the experiment sections.

        Args:
            yaml_path: Path to the experiment YAML file.
            cli_overrides: Optional dot-notation overrides, each applied to the
                section that owns its top-level key.
            warned: The file's unknown keys already warned about, if any.

        Returns:
            Tuple of (global sections, experiment sections).

        Raises:
            FileNotFoundError: If yaml_path does not exist or is a directory.
            PermissionError: If the file cannot be read for lack of
                permission; the error it wraps is its cause.
            ValueError: If the file is empty or holds only comments, or its
                top level is not a mapping of sections or has a key that is not
                text. Also if YAML refuses it (invalid syntax, an unknown tag, a
                key that is a list), it is not UTF-8, or it holds a value whose
                construction raises a ValueError, such as an impossible date;
                the error met is then its cause. Also if an override sets a
                value in a global section that is malformed. The message names
                the file.
            RuntimeError: If reading the file fails in any other way, such as
                an input/output error or a ``!!bool`` tag on text that is no
                boolean; the error it wraps is its cause.
        """
        from ..models.global_config import GlobalConfig

        source_path = Path(yaml_path)

        # 1. Load raw YAML
        raw_config = cls._read_config_file(
            source_path,
            not_found=lambda: f"Configuration file not found: {source_path}",
            loads_pipes=True,
        )

        cls._warn_unknown_sections(raw_config, warned)
        cls._refuse_keys_that_are_not_text(raw_config, source_path)

        # 2. Split global vs experiment sections
        global_field_names = set(GlobalConfig.model_fields.keys())
        global_sections = {}
        experiment_sections = {}

        for key, value in raw_config.items():
            if key in global_field_names:
                global_sections[key] = value
            else:
                experiment_sections[key] = value

        # 3. Apply CLI overrides (dot-notation keys)
        if cli_overrides:
            from ..components.builders import refused_section
            from ..utils.merge import dot_notation_update

            for dot_key, value in cli_overrides.items():
                # Determine which section owns this key
                top_key = dot_key.split(".")[0]
                if top_key in global_field_names:
                    refused = refused_section(global_sections, dot_key)
                    if refused:
                        raise ValueError(
                            f"Configuration file's {refused}, for the override of "
                            f"'{dot_key}' to apply: {source_path}"
                        )
                    dot_notation_update(global_sections, dot_key, value)
                else:
                    dot_notation_update(experiment_sections, dot_key, value)

        return global_sections, experiment_sections

    def _build_checked_global_config(
        self, global_sections: Dict[str, Any]
    ) -> "GlobalConfig":
        """Build the GlobalConfig and check its business rules.

        Warnings are logged; errors are logged and raised.

        Args:
            global_sections: The YAML file's global sections.

        Returns:
            The built GlobalConfig.

        Raises:
            ValueError: If the build fails or the business rules find errors.
        """
        from ..components.builders import GlobalConfigBuilder

        global_builder = GlobalConfigBuilder()
        global_config = global_builder.build(global_sections, resolve_env=True)
        global_result = self.validate_global_config(global_config)
        for warning in global_result.warnings:
            self.logger.warning(f"Global configuration warning: {warning}")
        if global_result.errors:
            for error in global_result.errors:
                self.logger.error(f"Global configuration error: {error}")
            details = "; ".join(str(error) for error in global_result.errors)
            raise ValueError(
                f"Global configuration validation failed with "
                f"{len(global_result.errors)} error(s): {details}"
            )
        return global_config

    @staticmethod
    def _configuration_error(
        summary: str, errors: List[Any], stage: str
    ) -> ConfigurationError:
        """Build the error a failed validation stage raises.

        Args:
            summary: What failed, without the error count.
            errors: The stage's validation errors.
            stage: The stage that found them.

        Returns:
            A ConfigurationError whose message lists the errors and whose
            context holds them as strings under "errors", with the stage.
        """
        details = [str(error) for error in errors]
        return ConfigurationError(
            f"{summary} with {len(details)} error(s): {'; '.join(details)}",
            context={"errors": details, "stage": stage},
        )

    def _validate_ports_early(self, config_dict: Dict[str, Any]) -> "ValidationResult":
        """Perform early port validation on raw config dict before instantiation.

        Conflicts are keyed only on the mappings the service model accepts:
        each mapping is read with the model's own reader, and a mapping the
        model refuses is left to the model, whose message names it. An empty
        ``tests:`` or ``ports:`` key is read as an empty list. A tests or
        ports value the model cannot read as a list, and a test, a services
        block or a service body that is not a mapping, are skipped, and left
        to the model.

        All of a test's mappings are read before a conflict is reported, so no
        suggested port is one that a mapping of the test publishes, or one
        already suggested for it. A refused mapping's port is kept out only when
        its host side, spaces around it aside, is plain ASCII digits. The raw
        configuration is read, so a default port the build gives a service later
        is not known here.

        Args:
            config_dict: Raw configuration dictionary

        Returns:
            Validation result with port conflict errors
        """
        # Import here to avoid circular imports
        from ..components.builders import acts_as_mapping, reads_as_list
        from ..components.validators import ValidationResult, suggest_free_port
        from ..models.service import read_port_mapping

        result = ValidationResult()

        # Extract port information from raw config
        # NOTE: Only validate within-test conflicts, not cross-test conflicts
        # Different tests run in isolation and can use the same ports

        tests = config_dict.get("tests") or []
        if not reads_as_list(tests):
            return result
        for test in tests:
            # ExperimentConfig refuses any other entry, naming its position
            if not acts_as_mapping(test):
                continue
            test_name = test.get("name", "unnamed_test")
            services = test.get("services")
            # TestConfig refuses a services block or a service body that is
            # not a mapping, and its message names it, so only mappings are
            # read here; a bare 'services:' key (None) holds no ports
            if not isinstance(services, Mapping):
                continue

            # Check within-test port conflicts only, keyed on the host port
            # and its protocol: Docker Compose publishes one host port on both
            # UDP and TCP. Every mapping is read once, before a conflict is
            # reported, so no suggested port is one that a later mapping
            # publishes.
            published = []
            test_used_ports = set()

            for service_name, service in services.items():
                if not isinstance(service, Mapping):
                    continue
                ports = service.get("ports") or []
                if not reads_as_list(ports):
                    continue
                for port_mapping in ports:
                    if not isinstance(port_mapping, str):
                        continue
                    try:
                        host_port, _, protocol = read_port_mapping(port_mapping)
                    except ValueError:
                        # ServiceConfig.validate_ports refuses this mapping, so
                        # it publishes no port, and its message names the
                        # mapping. A host side of plain ASCII digits is still
                        # kept out of a suggested alternative. A number of more
                        # than five digits is above every port, and int() may
                        # refuse one that long.
                        host_side = port_mapping.partition(":")[0].strip()
                        digits = host_side.lstrip("0")
                        if (
                            host_side.isascii()
                            and host_side.isdigit()
                            and len(digits) <= 5
                        ):
                            test_used_ports.add(int(digits or "0"))
                        continue
                    test_used_ports.add(host_port)
                    published.append((service_name, host_port, protocol))

            test_ports = {}
            for service_name, host_port, protocol in published:
                if (host_port, protocol) in test_ports:
                    suggested_port = suggest_free_port(host_port, test_used_ports)
                    if suggested_port is None:
                        suggestion = "No free port is near it"
                    else:
                        suggestion = f"Suggested alternative: {suggested_port}"
                        test_used_ports.add(suggested_port)
                    first_service = test_ports[host_port, protocol]
                    result.add_error(
                        f"tests.{test_name}.services.{service_name}.ports",
                        f"Port {host_port}/{protocol} already used by service "
                        f"{first_service} in the same test. {suggestion}",
                    )
                else:
                    test_ports[host_port, protocol] = service_name

        return result
