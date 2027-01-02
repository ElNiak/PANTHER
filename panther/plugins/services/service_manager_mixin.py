"""Shared command generation for PANTHER's service managers."""

import copy
import logging
import os
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, Union

from panther.config.core.utils.sensitive_keys import (
    environment_dump_command,
    secret_bearing_names,
)
from panther.core.command_processor import CommandProcessor, masked_command_text
from panther.core.command_processor.core.processor import CommandsRefusedTogetherError
from panther.core.command_processor.models import ShellCommand
from panther.core.command_processor.models.shell_command import CommandRefusedError
from panther.core.command_processor.utils.shell_utils import combine_shell_constructs
from panther.core.utils.config_summarizer import log_omega_config_summary
from panther.core.utils.logging_mixin import LoggerMixin
from panther.plugins.services.service_manager_utils import ServiceManagerUtilities

if TYPE_CHECKING:
    from panther.core.observer.management.event_manager import EventManager

RUN_CMD_SCHEMA = {
    "pre_compile_cmds": list,
    "compile_cmds": list,
    "post_compile_cmds": list,
    "pre_run_cmds": list,
    "run_cmd": {
        "working_dir": str,
        "command_binary": str,
        "command_args": (list, str),  # Allow both list and string
        "timeout": (int, float),
        "environment": dict,
    },
    "post_run_cmds": list,
}


def validate_structure(
    data: Any,
    schema: Union[type, Tuple[type, ...], list, Dict[str, Any]],
    path: str = "root",
):
    """Recursively validates a dictionary or list structure against a schema.

    Args:
        data: The data to validate.
        schema: The expected schema structure.
        path: The current path in the nested structure (for error messages).

    Raises:
        ValueError: If the structure does not match the schema.
        TypeError: If a value does not match the expected type.
    """
    if isinstance(schema, dict):
        if not isinstance(data, dict):
            raise TypeError(
                f"Expected a dictionary at '{path}', got {type(data).__name__}."
            )
        for key, value_schema in schema.items():
            if key in data:
                validate_structure(data[key], value_schema, path=f"{path}.{key}")
            else:
                raise ValueError(f"Missing key '{key}' in '{path}'.")
    elif isinstance(schema, list):
        if not isinstance(data, list):
            raise TypeError(f"Expected a list at '{path}', got {type(data).__name__}.")
        # Optionally, add item validation here if needed
    elif isinstance(schema, tuple):
        if not isinstance(data, schema):
            raise TypeError(
                f"Expected one of {schema} at '{path}', got {type(data).__name__}."
            )
    elif not isinstance(data, schema):
        raise TypeError(
            f"Expected {schema.__name__} at '{path}', got {type(data).__name__}."
        )


def validate_cmd(
    func: Callable[..., Dict[str, Any]],
) -> Callable[..., Dict[str, Any]]:
    """Decorator to validate command structure against the RUN_CMD_SCHEMA.

    The check and each command key are logged at DEBUG, the commands masked by
    ``masked_command_text``, on the logger of the manager whose method is
    decorated, or on this module's logger when the first argument has none.

    Args:
        func: The function to decorate

    Returns:
        The decorated function that validates its returned command structure
    """

    def wrapper(*args, **kwargs):
        command = func(*args, **kwargs)
        logger = getattr(args[0], "logger", None) if args else None
        if logger is None:
            logger = logging.getLogger(__name__)
        logger.debug(
            "Validating command structure against schema: %s",
            RUN_CMD_SCHEMA,
        )
        for key, value in command.items():
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug("Command key '%s': %s", key, masked_command_text(value))
        validate_structure(command, RUN_CMD_SCHEMA)
        return command

    return wrapper


def _processing_error(
    processor: CommandProcessor, commands: List[Any]
) -> Optional[Exception]:
    """Return the error of processing a copy of the commands, None without one.

    Any error but a CommandRefusedError comes from commands of a wrong shape,
    which is no refusal.

    Args:
        processor: The processor that checks the commands.
        commands: Texts, mappings and ShellCommands.
    """
    try:
        processor.process_command_list(copy.deepcopy(commands))
    except (AttributeError, LookupError, TypeError, ValueError) as error:
        return error
    return None


def _refused_command(
    processor: CommandProcessor, commands: Any
) -> Optional[tuple[Optional[int], str, CommandRefusedError]]:
    """Find the command of one phase that the command check refuses.

    The commands stay as they are, and nothing is logged above DEBUG.

    Args:
        processor: The processor that checks the phase.
        commands: The phase's commands, as the manager gave them.

    Returns:
        The place of the refused command in the phase, from 1, the command and
        the check's error. The place is None when only the construct that several
        items form is refused, which is then the command. None when nothing is
        refused, and for a phase that is no list or tuple: a text would be read
        letter by letter.
    """
    if not isinstance(commands, (list, tuple)):
        return None

    # Processing warns of a construct that is not closed. This reading only looks
    logger = logging.getLogger(combine_shell_constructs.__module__)

    def below_warning(record: logging.LogRecord) -> bool:
        return record.levelno < logging.WARNING

    logger.addFilter(below_warning)
    try:
        # The processor passes over items of any other type, and fails for the
        # whole phase at a mapping of a wrong shape
        alone = [
            (place, command, _processing_error(processor, [command]))
            for place, command in enumerate(commands, 1)
            if isinstance(command, (str, dict, ShellCommand))
        ]
        alone = [
            item
            for item in alone
            if item[2] is None or isinstance(item[2], CommandRefusedError)
        ]
        refusal = _processing_error(processor, [command for _, command, _ in alone])
    finally:
        logger.removeFilter(below_warning)

    if not isinstance(refusal, CommandRefusedError):
        return None
    for place, command, error in alone:
        # A mapping refused alone may pass with the items that close its construct
        if error is not None and error.command == refusal.command:
            shown = command if isinstance(command, str) else error.command
            return place, shown, error
    return None, refusal.command, refusal


class ServiceManagerMixin(LoggerMixin):
    """Comprehensive mixin for service managers that provides common patterns.

    It integrates with PANTHER's existing architecture.

    MRO: Base mixin. Used by: IUTServiceManagerMixin, TesterServiceManagerMixin
    """

    def __init__(self, *args, **kwargs):
        """Start with no commands; initialize_commands builds them later."""
        super().__init__(*args, **kwargs)

        self._commands_initialized = False
        self._run_cmd = None

    def standardized_initialization(
        self,
        service_config_to_test: Any,
        service_type: str,
        protocol: Any,
        implementation_name: str,
        event_manager: Optional["EventManager"] = None,
    ) -> None:
        """Perform standardized service manager initialization.

        This method sets up attributes and configuration but does NOT initialize commands.
        Commands should be initialized later in prepare() after Docker images are built.

        Args:
            service_config_to_test: Service configuration
            service_type: Type of service
            protocol: Protocol configuration
            implementation_name: Implementation name
            event_manager: Event manager instance
        """
        # Set up standard attributes
        ServiceManagerUtilities.setup_service_attributes(
            self, service_config_to_test, service_type, protocol, implementation_name
        )

        # Store event manager
        self.event_manager = event_manager

        self.log_initialization(implementation_name, service_type)
        log_omega_config_summary(
            self.logger,
            f"Loaded {self.__class__.__name__} configuration for "
            f"'{implementation_name}'",
            service_config_to_test,
        )

    @validate_cmd
    def initialize_commands(self) -> dict:
        """Initializes and generates a dictionary of commands for each stage.

        The stages of the process are pre-compile, compile, post-compile, pre-run,
        run and post-run.

        The dictionary keys are:
            - "pre_compile_cmds": Commands to be executed before compilation.
            - "compile_cmds": Commands to be executed during compilation.
            - "post_compile_cmds": Commands to be executed after compilation.
            - "pre_run_cmds": Commands to be executed before running.
            - "run_cmd": Command to be executed to run the main process.
            - "post_run_cmds": Commands to be executed after running.

        Returns:
            dict: A dictionary containing the commands for each stage.

        Raises:
            ValueError: The command check refuses a command, which then runs in
                no environment. The text names the service, the stage and the
                command, its secrets masked.
        """
        # Use CommandProcessor for intelligent command processing
        processor = CommandProcessor()

        # Get commands from the respective methods and process them
        self.logger.debug(
            "Generating commands for service '%s' - pre-compile", self.service_name
        )
        pre_compile = self._generated("pre-compile", self.generate_pre_compile_commands)
        self.logger.debug(
            "Generating commands for service '%s' - compile", self.service_name
        )
        for cmd in pre_compile:
            if isinstance(cmd, ShellCommand):
                cmd.metadata.is_critical = (
                    True  # Ensure pre-compile commands are critical
                )
        compile_cmds = self._generated("compile", self.generate_compile_commands)
        self.logger.debug(
            "Generating commands for service '%s' - post-compile", self.service_name
        )
        for cmd in compile_cmds:
            if isinstance(cmd, ShellCommand):
                cmd.metadata.is_critical = True
        post_compile = self._generated(
            "post-compile", self.generate_post_compile_commands
        )
        self.logger.debug(
            "Generating commands for service '%s' - pre-run", self.service_name
        )
        pre_run = self._generated("pre-run", self.generate_pre_run_commands)
        self.logger.debug(
            "Generating commands for service '%s' - post-run", self.service_name
        )
        post_run = self._generated("post-run", self.generate_post_run_commands)

        # Special handling for run_cmd which is a dict, not a list
        self.logger.debug("Generating run command for service '%s'", self.service_name)
        run_cmd = self.apply_working_directory(
            self.apply_command_override(
                self._generated("run", self.generate_run_command)
            )
        )

        # Build the complete command structure
        command_structure = {
            "pre_compile_cmds": pre_compile,
            "compile_cmds": compile_cmds,
            "post_compile_cmds": post_compile,
            "pre_run_cmds": pre_run,
            "run_cmd": run_cmd,
            "post_run_cmds": post_run,
        }

        # Process the entire structure through CommandProcessor for consistency
        try:
            self._run_cmd = processor.process_commands(
                command_structure, target_format="service"
            )
        except Exception as e:
            # Only what is no refusal goes on with the commands as given
            self._stop_at_a_refused_command(processor, command_structure)
            if isinstance(e, CommandsRefusedTogetherError):
                which = "commands of the service, read together, are"
                raise self._refused(which, e.command, e) from e
            self.logger.warning(
                f"Failed to process complete command structure: {e}, using fallback"
            )
            self._run_cmd = command_structure

        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug("Run commands: %s", masked_command_text(self._run_cmd))

        # Note: Network substitutions are now handled by placeholder resolution
        # in the environment's _resolve_network_placeholders_in_commands method
        self._commands_initialized = True
        self.logger.debug("Commands initialized for service '%s'", self.service_name)
        return self._run_cmd

    def _generated(self, stage: str, generate: Callable[[], Any]) -> Any:
        """Return what one of the generate methods gives.

        A ShellCommand is checked where it is built, which is in that method.

        Args:
            stage: The stage's name, as the error shows it.
            generate: The generate method of the stage.

        Raises:
            ValueError: The command check refuses a command that the method
                builds. Any other error of the method passes unchanged.
        """
        try:
            return generate()
        except CommandRefusedError as error:
            which = f"a {stage} command is"
            raise self._refused(which, error.command, error) from error

    def _refused(
        self, which: str, command: str, error: CommandRefusedError
    ) -> ValueError:
        """Return the error that names a refused command, its secrets masked."""
        shown = f"\nRefused: {masked_command_text(command)}" if command else ""
        return ValueError(
            f"Service '{self.service_name}': {which} refused. {error}{shown}"
        )

    def _stop_at_a_refused_command(
        self, processor: CommandProcessor, command_structure: Dict[str, Any]
    ) -> None:
        """Raise the error that names a refused command, if there is one.

        The run command is not read: the command check does not cover it.

        Args:
            processor: The processor that checks the commands.
            command_structure: The commands of every stage.

        Raises:
            ValueError: The command check refuses a command.
        """
        for key, commands in command_structure.items():
            if key == "run_cmd":
                continue
            refused = _refused_command(processor, commands)
            if refused is None:
                continue
            place, command, error = refused
            stage = key.removesuffix("_cmds").replace("_", "-")
            which = (
                f"{stage} commands, read together, are"
                if place is None
                else f"{stage} command {place} is"
            )
            raise self._refused(which, command, error) from error

    def apply_command_override(self, run_cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Replace the generated run command with the service's command_override.

        Each line break of the override (CR LF, LF, CR, or any other break
        str.splitlines knows, such as NEL or a Unicode line separator) becomes
        one space, so a multi-line override keeps its argument boundaries;
        other whitespace inside the arguments is passed on as written. The
        first word then becomes the binary and the rest, possibly empty, its
        arguments. The working directory, timeout
        and environment stay as generated, so an execution environment's
        wrapper and the run timeout apply to the override as to a generated
        command.

        Args:
            run_cmd: The run command dict that generate_run_command returned.

        Returns:
            run_cmd itself when the service's override is not text with
            something in it, else a copy of it with command_binary and
            command_args taken from the override.
        """
        override = self._command_override()
        if override is None:
            return run_cmd
        one_line = " ".join(override.splitlines())
        words = one_line.strip().split(None, 1)
        self.logger.info(
            "Service '%s' runs its command_override instead of its generated "
            "run command",
            self.service_name,
        )
        return {
            **run_cmd,
            "command_binary": words[0],
            "command_args": words[1] if len(words) > 1 else "",
        }

    def _command_override(self) -> Optional[str]:
        """Return the service's command_override when it is text with something in it.

        Returns:
            The override as written, or None when the service sets none, a
            blank one, or one that is not text.
        """
        override = getattr(self.service_config_to_test, "command_override", None)
        if not isinstance(override, str) or not override.strip():
            return None
        return override

    def apply_working_directory(self, run_cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Run the service's command from its configured working_directory.

        The run's working directory becomes the service's working_directory.
        Under Docker Compose it is also the container's working_dir, so every
        phase's commands start there. When the service sets no
        command_override, a binary written relative to the generated working
        directory (it holds a '/', such as ./miniP_server, and does not start
        with one) is first joined to that directory, so the same file runs; a
        bare name such as echo, which the shell looks up on PATH, an empty
        binary, an absolute one, and any binary when the generated directory is
        not an absolute path are left as written. An override's binary is left
        as written: it is read from the configured directory.

        Args:
            run_cmd: The run command dict, after apply_command_override.

        Returns:
            run_cmd itself when the service's working_directory is not text
            with something in it, else a copy of it with working_dir set to
            the working_directory and command_binary made absolute as above.
        """
        working_directory = getattr(
            self.service_config_to_test, "working_directory", None
        )
        if not isinstance(working_directory, str) or not working_directory.strip():
            return run_cmd
        updated = {**run_cmd, "working_dir": working_directory}
        generated_dir = run_cmd.get("working_dir")
        binary = run_cmd.get("command_binary")
        if (
            self._command_override() is None
            and isinstance(generated_dir, str)
            and os.path.isabs(generated_dir)
            and isinstance(binary, str)
            and "/" in binary
            and not os.path.isabs(binary)
        ):
            updated["command_binary"] = os.path.normpath(
                os.path.join(generated_dir, binary)
            )
        self.logger.info(
            "Service '%s' runs from its working_directory %s",
            self.service_name,
            working_directory,
        )
        return updated

    @property
    def run_cmd(self) -> Dict[str, Any]:
        """Get the run command structure."""
        if self._run_cmd is None:
            self.initialize_commands()
        return self._run_cmd

    @run_cmd.setter
    def run_cmd(self, value: Dict[str, Any]) -> None:
        """Set the run command structure."""
        self._run_cmd = value

    def generate_pre_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate pre-compile commands. Override in subclasses."""
        self.emit_command_generation_started("pre_compile")

        # ShellCommand is imported at the top of the file, so we use it directly
        # for better shell command representation with metadata and proper escaping

        # The saved environment shows a placeholder for each secret PANTHER finds
        variables = getattr(self, "environments", None) or {}
        dump = environment_dump_command(
            variables, secret_bearing_names(variables.items())
        )

        # Using ShellCommand objects for better structure, error handling, and debugging support
        commands: List[ShellCommand] = [
            ShellCommand(
                command="set -x;",
                is_critical=True,
            ),
            ShellCommand(
                command="export SHELLOPTS;",
                is_critical=True,
                is_environment_variable_assignment=True,
            ),
            ShellCommand(
                command="export PATH=$PATH:$ADDITIONAL_PATH;",
                is_environment_variable_assignment=True,  # Non-critical as ADDITIONAL_PATH might be empty (TODO - set defaults?)
            ),
            ShellCommand(
                command="export PYTHONPATH=$PYTHONPATH:$ADDITIONAL_PYTHONPATH;",
                is_environment_variable_assignment=True,  # Non-critical as ADDITIONAL_PYTHONPATH might be empty (TODO - set defaults?)
            ),
            ShellCommand(
                command=f"{dump} >> /app/logs/env.log;",
                is_critical=False,
            ),
        ]
        for cmd in commands:
            self.logger.debug("Generated pre-compile command: %s", cmd)
        return commands

    def generate_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate compile commands. Override in subclasses."""
        return []

    def generate_post_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate post-compile commands. Override in subclasses."""
        return []

    def generate_pre_run_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate pre-run commands. Override in subclasses."""
        return []

    def generate_post_run_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate post-run commands. Override in subclasses."""
        return []

    def generate_run_command(self) -> Dict[str, Any]:
        """Return the run command of a manager that renders none of its own.

        A manager with a callable ``_get_binary_path`` (every manager on the
        QUIC base has one) starts the path it returns, with no arguments, from
        /app; the role hooks are not called. That path is the binary name
        joined to the manager's working_dir. Without a working_dir it is the
        binary name as the hook returns it: a name without a '/' the shell
        looks up on PATH; a relative path holding a '/' is read from /app, and
        apply_working_directory joins it to /app when the service configures a
        working_directory. Under Docker Compose the entrypoint first runs
        ``ldd`` on the binary from the run's working directory and exits when
        ldd fails; ldd does not search PATH, so there a binary that only a
        PATH lookup finds stops the run. Any other manager gets an ``echo``
        placeholder, which starts nothing.

        Returns:
            Dict[str, Any]: The run command, with the keys working_dir, command_binary,
            command_args, timeout and environment.
        """
        binary_path = getattr(self, "_get_binary_path", None)
        if callable(binary_path):
            return {
                "working_dir": "/app",
                "command_binary": binary_path(),
                "command_args": "",
                "timeout": self.service_config_to_test.timeout,
                "environment": {},
            }
        return {
            "working_dir": "/app",
            "command_binary": "echo",
            "command_args": "No run command implemented",
            "timeout": self.service_config_to_test.timeout,
            "environment": {},
        }

    def finalize_commands(self) -> Dict[str, Any]:
        """Finalize and structure all commands for the service.

        Preserves any modifications made by execution environments.

        Returns:
            dict: Complete command structure
        """
        service_name = getattr(self, "service_name", "unknown")
        self.logger.info(
            f"ServiceManagerMixin.finalize_commands called for {service_name}"
        )

        # Only initialize commands if not already done
        if not self._commands_initialized:
            self.initialize_commands()
        else:
            self.logger.debug(
                f"Commands already initialized for {service_name}, skipping duplicate initialization"
            )

        # Commands already generated in initialize_commands(), retrieve them from run_cmd
        pre_compile = self.run_cmd.get("pre_compile_cmds", [])
        compile_cmds = self.run_cmd.get("compile_cmds", [])
        post_compile = self.run_cmd.get("post_compile_cmds", [])
        pre_run = self.run_cmd.get("pre_run_cmds", [])
        post_run = self.run_cmd.get("post_run_cmds", [])
        run_cmd = self.run_cmd.get("run_cmd", {})

        # Get existing execution environment modifications
        existing_pre_compile = self.run_cmd.get("pre_compile_cmds", [])
        existing_compile = self.run_cmd.get("compile_cmds", [])
        existing_post_compile = self.run_cmd.get("post_compile_cmds", [])
        existing_pre_run = self.run_cmd.get("pre_run_cmds", [])
        existing_post_run = self.run_cmd.get("post_run_cmds", [])
        existing_run_cmd = self.run_cmd.get("run_cmd", {})

        # Helper function to merge commands without duplicates
        def merge_commands_unique(existing, new):
            """Merge command lists, avoiding duplicates based on command content."""
            if not existing:
                return new
            if not new:
                return existing

            # Convert to comparable format for deduplication
            existing_commands = set()
            for cmd in existing:
                cmd_str = (
                    cmd
                    if isinstance(cmd, str)
                    else (
                        str(cmd.get("command", cmd))
                        if hasattr(cmd, "get")
                        else str(cmd)
                    )
                )
                existing_commands.add(cmd_str)

            # Add only new commands that don't already exist
            unique_new = []
            for cmd in new:
                cmd_str = (
                    cmd
                    if isinstance(cmd, str)
                    else (
                        str(cmd.get("command", cmd))
                        if hasattr(cmd, "get")
                        else str(cmd)
                    )
                )
                if cmd_str not in existing_commands:
                    unique_new.append(cmd)

            return existing + unique_new

        # Merge execution environment modifications with generated commands, avoiding duplicates
        # Execution environment commands come first, then unique service-specific commands
        self.run_cmd.update(
            {
                "pre_compile_cmds": merge_commands_unique(
                    existing_pre_compile, pre_compile
                ),
                "compile_cmds": merge_commands_unique(existing_compile, compile_cmds),
                "post_compile_cmds": merge_commands_unique(
                    existing_post_compile, post_compile
                ),
                "pre_run_cmds": merge_commands_unique(existing_pre_run, pre_run),
                "post_run_cmds": merge_commands_unique(existing_post_run, post_run),
                "run_cmd": run_cmd,
            }
        )

        if self.logger.isEnabledFor(logging.DEBUG):
            for phase, cmds in self.run_cmd.items():
                if isinstance(cmds, list):
                    self.logger.debug("Phase '%s' has %d commands", phase, len(cmds))
                    for cmd in cmds:
                        self.logger.debug(" - Command: %s", masked_command_text(cmd))
                else:
                    self.logger.debug(
                        "Phase '%s' has command: %s", phase, masked_command_text(cmds)
                    )

        return self.run_cmd

    def is_tester(self) -> bool:
        """Check if this is a tester service."""
        service_type = getattr(self, "service_type", "").upper()
        return service_type == "TESTERS"
