"""Environment management functionality for test cases."""

import logging
import shlex
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from panther.plugins.environments.environment_event_methods import (
    failure_text,
    setup_failure_was_sent,
)
from panther.plugins.environments.environment_interface import IEnvironmentPlugin
from panther.plugins.environments.execution_environment.execution_environment_interface import (
    IExecutionEnvironment,
)
from panther.plugins.environments.network_environment.network_environment_interface import (
    INetworkEnvironment,
)

if TYPE_CHECKING:
    from panther.core.events.environment.emitter import EnvironmentEventEmitter


class EnvironmentManagementMixin:
    """Mixin providing environment management capabilities for test cases."""

    # Each environment whose last teardown failed, by its id, with its record.
    # Holding the environment keeps its id from being given to another object
    _failed_environments: Optional[
        Dict[int, Tuple[IEnvironmentPlugin, Dict[str, Optional[str]]]]
    ] = None

    @property
    def teardown_failures(self) -> List[Dict[str, Optional[str]]]:
        """One record per environment whose last teardown failed.

        Each has ``environment``, the environment's class; ``error``, the first
        line of each error met, joined with "; "; and ``command``, the shell
        command that removes what is left, None when there is none.
        """
        return [record for _env, record in (self._failed_environments or {}).values()]

    def setup_environment(self) -> None:
        """Set up test environment using configured plugins.

        An error that ends the set-up is sent with one environment setup failed
        event: that of the environment which met it, else the test case's own.

        Raises:
            Exception: Whatever ended the set-up, unchanged.
        """
        # Prevent duplicate setup calls
        if (
            hasattr(self, "_environment_setup_complete")
            and self._environment_setup_complete
        ):
            self.logger.debug("Environment setup already completed, skipping")
            return

        self.logger.info("Setting up test environment")

        try:
            # Get environment emitter from registry
            env_emitter = None
            if self.emitter_registry:
                env_emitter = self.emitter_registry.environment_emitter
            env_id = f"{self.test_config.network_environment.type}_{self.test_name}"

            # Emit environment setup started event
            if env_emitter:
                env_emitter.emit_environment_setup_started(
                    environment_id=env_id,
                    environment_name=self.test_name,
                    environment_type=self.test_config.network_environment.type,
                    setup_config={"test_case": self.test_name},
                )

            # Setup network environment
            network_plugin: Optional[IEnvironmentPlugin] = None
            network_env_config = self.test_config.network_environment
            if network_env_config:
                network_plugin = self._setup_network_environment(network_env_config)

            if not network_plugin:
                raise ValueError(
                    f"Network environment plugin not found for type: {self.test_config.network_environment.type}"
                )

            # Setup execution environments
            exec_env_configs = self.test_config.execution_environment or []
            for exec_env_config in exec_env_configs:
                self._setup_execution_environment(exec_env_config)

            if isinstance(network_plugin, INetworkEnvironment):
                # Initialize network environment
                self.logger.info(
                    f"Initializing network environment: {network_plugin.name}"
                )

                network_plugin.setup_environment(
                    services_managers=self.service_managers,
                    test_config=self.test_config,
                    global_config=self.global_config,
                    timestamp=time.strftime("%Y%m%d_%H%M%S"),
                    plugin_manager=self.plugin_manager,
                    execution_environment=self.execution_environment_plugins,
                )
            else:
                raise RuntimeError(
                    f"Network environment plugin is not of type INetworkEnvironment: {network_plugin}"
                )

            # Emit environment setup completed event
            if env_emitter:
                env_emitter.emit_environment_setup_completed(
                    environment_id=f"{self.test_config.network_environment.type}_{self.test_name}",
                    environment_name=self.test_name,
                    environment_type=self.test_config.network_environment.type,
                    setup_details={
                        "network_environment": network_env_config,
                        "execution_environment": exec_env_configs,
                        "test_case": self.test_name,  # Add test case name to setup details
                    },
                )

            self.logger.info("Environment setup completed")

            # Mark setup as complete to prevent duplicate calls
            self._environment_setup_complete = True

        except Exception as e:
            self.logger.error(
                f"Failed to setup environment: {failure_text(e, self.logger)}"
            )
            self._send_setup_failure(env_emitter, e)
            raise

    def _send_setup_failure(
        self, env_emitter: Optional["EnvironmentEventEmitter"], error: Exception
    ) -> None:
        """Send the test's environment setup failed event.

        An environment that sent the same error already keeps it: the failure is
        told once. An error met here is logged and not raised, so that the one
        that ended the set-up goes on.

        Args:
            env_emitter: The test case's emitter of environment events, if any.
            error: What ended the set-up.
        """
        try:
            text = failure_text(error, self.logger)
            if not env_emitter or setup_failure_was_sent(
                text, self.environment_plugin_manager
            ):
                return
            # The set-up may have ended because the test has no such section
            network_config = getattr(self.test_config, "network_environment", None)
            env_type = getattr(network_config, "type", None) or "unknown"
            env_emitter.emit_environment_setup_failed(
                environment_id=f"{env_type}_{self.test_name}",
                environment_name=self.test_name,
                environment_type=env_type,
                error_message=text,
                error_type=type(error).__name__,
            )
        except Exception as e:
            self.logger.error(
                f"Could not send the failed environment setup: {type(e).__name__}: {e}"
            )

    def _setup_network_environment(self, config: Any) -> IEnvironmentPlugin:
        """Set up network environment plugin.

        The plugin's ``initialize`` call is reported as environment
        initialization started, and as initialization failed when it raises.
        When it returns, the plugin reports initialization completed, with the
        time ``initialize`` took and the started event's id, name and type.
        Whatever ends this set-up once the plugin manager has returned the
        plugin and before the plugin is kept, an interrupt included, the plugin
        is unsubscribed from the event manager, after the failed event if there
        is one.

        Returns:
            The plugin the plugin manager creates for the type, which need not
            be a network environment: ``setup_environment`` checks that.
        """
        env_type = config.type
        self.logger.info(f"Setting up network environment: {env_type}")

        network_plugin: Optional[IEnvironmentPlugin] = None
        kept = False
        try:
            env_emitter = None
            if self.emitter_registry:
                env_emitter = self.emitter_registry.environment_emitter
            env_id = f"{env_type}_{self.test_name}"

            # Create network environment instance directly
            network_plugin_class = self.plugin_manager.create_environment_manager(
                environment=self.test_config.network_environment.type,
                test_config=self.test_config,
                environment_dir=self.test_experiment_dir,
                output_dir=self.test_experiment_dir,
                event_manager=self.event_manager,
            )

            # network_plugin_class is already the instance from create_environment_manager
            network_plugin = network_plugin_class

            # Configure the plugin
            network_plugin.service_managers = self.service_managers
            network_plugin.config = self.test_config

            # Prepare the environment
            if env_emitter:
                env_emitter.emit_environment_initialization_started(
                    environment_id=env_id,
                    environment_name=self.test_name,
                    environment_type=env_type,
                    initialization_type="network",
                )
            initialize_started = time.monotonic()
            try:
                network_plugin.initialize(
                    self.test_config,
                    self.test_experiment_dir,
                    self.event_manager,
                    self.global_config,
                )
            except Exception as e:
                if env_emitter:
                    env_emitter.emit_environment_initialization_failed(
                        environment_id=env_id,
                        environment_name=self.test_name,
                        environment_type=env_type,
                        error_message=failure_text(e, self.logger),
                        error_details={"error_type": type(e).__name__},
                    )
                raise
            # The started event goes through the test case's emitter_registry and
            # the completed event through the plugin's own emitter. A TestCase
            # always has a registry, and in a run both emitters wrap the same
            # EventManager, so the two events pair. A host built without a
            # registry sends no started event, though the plugin may still send
            # the completed one.
            network_plugin.notify_environment_initialized(
                duration_seconds=time.monotonic() - initialize_started,
                environment_id=env_id,
                environment_name=self.test_name,
                environment_type=env_type,
            )

            # Add to environment managers
            self.environment_plugin_manager.append(network_plugin)
            kept = True
            self.logger.info(
                f"Added network plugin to environment_plugin_manager. Current count: {len(self.environment_plugin_manager)}"
            )

            self.logger.info(f"Network environment {env_type} set up successfully")
            return network_plugin

        except Exception as e:
            self.logger.error(
                f"Failed to setup network environment: {failure_text(e, self.logger)}"
            )
            raise

        finally:
            # The plugin subscribed to the event manager when it was built,
            # and the test's teardown reaches only the plugins appended
            # above: one whose set-up ended before that leaves the manager
            # here, so it hears no later test's events.
            if network_plugin is not None and not kept:
                self._unsubscribe_environment(network_plugin)

    def _unsubscribe_environment(self, environment: IEnvironmentPlugin) -> None:
        """Take an environment off the event manager, if there is one.

        An error of the event manager is logged and not raised, so that the
        error that ended the environment's set-up is the one that goes on.

        Args:
            environment: The environment that is to hear no later event.
        """
        if self.event_manager is None:
            return
        try:
            self.event_manager.unregister_observer(environment)
        except Exception as e:
            self.logger.warning(
                "Could not unsubscribe the environment '%s' from the events: %s: %s",
                type(environment).__name__,
                type(e).__name__,
                e,
            )

    def _setup_execution_environment(self, config: Any) -> None:
        """Set up execution environment plugin."""
        env_type = config.type
        self.logger.info(f"Setting up execution environment: {env_type}")

        try:
            # Get execution environment plugin class
            exec_plugin_class = self.plugin_manager.create_environment_manager(
                environment=config.type,
                test_config=self.test_config,
                environment_dir=self.test_experiment_dir,
                output_dir=self.test_experiment_dir,
                event_manager=self.event_manager,
            )

            if exec_plugin_class and isinstance(
                exec_plugin_class, IExecutionEnvironment
            ):
                # exec_plugin_class is already the instance from create_environment_manager
                exec_plugin = exec_plugin_class

                # Configure the plugin
                exec_plugin.service_managers = self.service_managers
                exec_plugin.config = self.test_config

                # Add to execution environments
                self.environment_plugin_manager.append(exec_plugin)
                self.execution_environment_plugins.append(exec_plugin)

                self.logger.info(
                    f"Execution environment {env_type} set up successfully"
                )
            else:
                self.logger.warning(
                    f"Could not create execution environment plugin: {env_type}"
                )

        except Exception as e:
            self.logger.error(f"Failed to setup execution environment: {e}")
            # Continue with other environments

    def teardown_environment(self) -> None:
        """Tear down test environment using configured plugins.

        Each environment manager tears down first; then every service manager
        stops (``teardown_services``), before the environment's teardown
        completed and destroyed events. Those two events name the network
        environment's class. They are sent only when no environment's teardown
        failed. A failed network environment sends its own teardown failed
        event; any other failed environment gets one here. ``teardown_failures``
        names each environment whose teardown failed; the test's verdict does
        not change.

        An error met once every environment manager was called, while the
        services stop or an event is sent, sends one environment error event
        and still ends the teardown: a later call does nothing. An interrupt
        does not end it: the next call starts over.
        """
        # Prevent duplicate teardown calls
        if (
            hasattr(self, "_environment_teardown_complete")
            and self._environment_teardown_complete
        ):
            self.logger.debug("Environment teardown already completed, skipping")
            return

        self.logger.info("Tearing down test environment")

        raised: Dict[int, str] = {}
        try:
            for env_manager in self.environment_plugin_manager:
                try:
                    # Check if this specific environment manager is already torn down
                    if (
                        hasattr(env_manager, "teardown_complete")
                        and env_manager.teardown_complete
                    ):
                        self.logger.debug(
                            "Environment '%s' already torn down, skipping",
                            env_manager.__class__.__name__,
                        )
                        continue

                    self._forget_teardown_error(env_manager)
                    env_manager.teardown_environment()
                    self._record_failed_teardown(env_manager)
                    self.logger.info(
                        "Test environment torn down via '%s'",
                        env_manager.__class__.__name__,
                    )
                except Exception as e:
                    self.logger.error(
                        "Failed to tear down test environment via '%s': %s",
                        env_manager.__class__.__name__,
                        e,
                        exc_info=True,
                    )
                    raised[id(env_manager)] = type(e).__name__
                    self._record_failed_teardown(env_manager, e)

            self.teardown_services()

            # The events name the network environment: the one environment
            # manager that is not an execution environment
            env_type = "unknown"
            for env_manager in self.environment_plugin_manager:
                if not any(
                    env_manager is exec_plugin
                    for exec_plugin in self.execution_environment_plugins
                ):
                    env_type = env_manager.__class__.__name__
                    break

            self.environment_plugin_manager.clear()
            self.execution_environment_plugins.clear()

            env_emitter = None
            if self.emitter_registry:
                env_emitter = self.emitter_registry.environment_emitter
            if env_emitter:
                failed = self._failed_environments or {}
                for env_manager, record in failed.values():
                    # A network environment keeps the error it sent
                    if isinstance(getattr(env_manager, "teardown_error", None), str):
                        continue
                    env_emitter.emit_environment_teardown_failed(
                        environment_id=f"{record['environment']}_{self.test_name}",
                        environment_name=self.test_name,
                        environment_type=record["environment"],
                        error_message=record["error"],
                        error_type=raised.get(id(env_manager)),
                    )
            # Emit teardown completed event
            if env_emitter and not self.teardown_failures:
                env_emitter.emit_environment_teardown_completed(
                    environment_id=f"{env_type}_{self.test_name}",
                    environment_name=self.test_name,
                    environment_type=env_type,
                    cleanup_details={"test_name": self.test_config.name},
                )
                # Emit environment destroyed event (resources fully released)
                env_emitter.emit_environment_destroyed(
                    environment_id=f"{env_type}_{self.test_name}",
                    environment_name=self.test_name,
                    environment_type=env_type,
                    cleanup_summary={"test_name": self.test_config.name},
                )

            # Each failed environment has its own line above
            if not self.teardown_failures:
                self.logger.info("Environment teardown completed")

            # Mark teardown as complete to prevent duplicate calls
            self._environment_teardown_complete = True

        except Exception as e:
            # Every environment was called once, since the loop above lets none
            # of their errors out: no later call does it again. An interrupt
            # does not come here, so the teardown it cut starts over with these
            # lists
            self.environment_plugin_manager.clear()
            self.execution_environment_plugins.clear()
            self._environment_teardown_complete = True
            self.logger.error(f"Environment teardown failed: {e}")
            # Emit environment error event
            env_emitter = None
            if self.emitter_registry:
                env_emitter = self.emitter_registry.environment_emitter
            if env_emitter:
                env_emitter.emit_environment_error(
                    environment_id=f"unknown_{self.test_name}",
                    environment_name=self.test_name,
                    environment_type="unknown",
                    error_message=str(e),
                    error_type=type(e).__name__,
                )

    def _forget_teardown_error(self, env_manager: IEnvironmentPlugin) -> None:
        """Clear the error a lifecycle manager kept from an earlier teardown.

        The manager clears it itself only when a teardown reaches its
        ``docker compose down``, and a later call may end before that.

        Args:
            env_manager: The environment about to be torn down.
        """
        try:
            lifecycle_manager = getattr(env_manager, "lifecycle_manager", None)
            if lifecycle_manager is not None:
                lifecycle_manager.teardown_error = None
        except Exception as e:
            self.logger.debug(
                "Could not clear the last teardown error of '%s': %s",
                type(env_manager).__name__,
                type(e).__name__,
            )

    def _record_failed_teardown(
        self, env_manager: IEnvironmentPlugin, raised: Optional[Exception] = None
    ) -> None:
        """Keep one record of an environment whose teardown failed.

        A teardown can be called again: the record then follows the
        environment's latest call, and goes when that call met no error.
        Nothing is raised from here, since the other environments and the
        services are still to be torn down.

        Args:
            env_manager: The environment that was torn down.
            raised: The error its teardown raised, if any.
        """
        errors = self._teardown_errors(env_manager, raised)
        if self._failed_environments is None:
            self._failed_environments = {}
        if not errors:
            self._failed_environments.pop(id(env_manager), None)
            return
        record = {
            "environment": type(env_manager).__name__,
            "error": "; ".join(errors),
            "command": self._removal_command(env_manager),
        }
        self._failed_environments[id(env_manager)] = (env_manager, record)

    def _teardown_errors(
        self, env_manager: IEnvironmentPlugin, raised: Optional[Exception]
    ) -> List[str]:
        """Return the first line of each error an environment's teardown met.

        A teardown failed when the environment's lifecycle manager kept an
        error, which the environment itself only logs, when the environment says
        that its teardown is not complete, or when it raised. A Docker Compose
        environment has such a manager; a Localhost or Shadow one has a stand-in
        for it once Docker did not remove its container.
        An execution environment says neither of the first two, so only an error
        it raises counts. That one is kept even when the environment cannot be
        read for the others.

        Args:
            env_manager: The environment that was torn down.
            raised: The error its teardown raised, if any.

        Returns:
            The errors in that order, each once; empty when none was met.
        """
        told = [] if raised is None else [self._error_line(raised)]
        kept = []
        incomplete = False
        try:
            incomplete = getattr(env_manager, "teardown_complete", None) is False
            lifecycle_manager = getattr(env_manager, "lifecycle_manager", None)
            kept.append(getattr(lifecycle_manager, "teardown_error", None))
            if incomplete:
                kept.append(getattr(env_manager, "teardown_error", None))
        except Exception as e:
            self.logger.debug(
                "Could not read the teardown errors of '%s': %s",
                type(env_manager).__name__,
                type(e).__name__,
            )
        errors = [self._error_line(e) for e in kept if isinstance(e, str) and e]
        errors += told
        if incomplete and not errors:
            errors = ["not completed"]
        return list(dict.fromkeys(errors))

    def _error_line(self, error: Any) -> str:
        """Return the first line of an error's text, or its class without one."""
        try:
            lines = str(error).strip().splitlines()
        except Exception as e:
            self.logger.debug(
                "The text of a teardown's %s cannot be made: %s",
                type(error).__name__,
                type(e).__name__,
            )
            lines = []
        return lines[0] if lines else type(error).__name__

    def _removal_command(self, env_manager: IEnvironmentPlugin) -> Optional[str]:
        """Return the shell command that removes what an environment left, if any."""
        try:
            lifecycle_manager = getattr(env_manager, "lifecycle_manager", None)
            if lifecycle_manager is not None:
                return str(lifecycle_manager.removal_command())
            # The one container of Shadow and localhost, as they remove it
            docker_name = getattr(env_manager, "docker_name", None)
            if docker_name:
                return shlex.join(["docker", "rm", "-f", str(docker_name)])
        except Exception as e:
            self.logger.debug(
                "No command removes what '%s' left: %s",
                type(env_manager).__name__,
                type(e).__name__,
            )
        return None

    def deploy_services(self) -> None:
        """Deploy services through environment managers.

        Before deploying, it logs one INFO line per service naming its
        feature flags. Each network environment's ``run()`` is reported per
        service manager: deployment started before it, then deployment
        completed (with the manager's ports and the run's duration) when it
        returns, or deployment failed (with the error's message and type)
        when it raises, and the error then propagates. An environment's own
        completed event that cannot be sent also ends the deployment, and
        leaves the services reported as completed. Once every network
        environment has deployed, it emits one environment ready event naming
        the deployed services and each network environment class once.
        An environment deployment failed event names the network environment
        whose deployment was in progress when the error was raised, from its
        started event until its completed event has been sent; an error
        raised outside any environment's deployment sends no such event; it
        is logged and propagates.
        """
        self.logger.info("Deploying services")

        # Initialize variables outside try block to ensure they're always available
        service_names = {}
        env_emitter = None
        deploying_plugin = None
        # The last environment whose services were all reported as completed
        reported_plugin = None

        try:
            # Get environment emitter if available
            if self.emitter_registry:
                env_emitter = self.emitter_registry.environment_emitter

            service_names = self.get_service_names_and_metadata()
            for service_name, metadata in service_names.items():
                features = metadata["features"]
                self.logger.info(
                    "Service '%s' (%s) features: %s",
                    service_name,
                    metadata["implementation"],
                    (
                        ", ".join(f"{name}={flag}" for name, flag in features.items())
                        or "none declared"
                    ),
                )

            successful_deployment = False
            deployed_environments = []
            # Deploy through each environment plugin
            for env_plugin in self.environment_plugin_manager:
                if self.logger.isEnabledFor(logging.DEBUG):
                    self.logger.debug(
                        f"Processing environment plugin: {type(env_plugin)} - {env_plugin.__class__.__name__}"
                    )
                    self.logger.debug(
                        f"Plugin MRO: {[cls.__name__ for cls in env_plugin.__class__.__mro__]}"
                    )
                    try:
                        network_flag = (
                            env_plugin.is_network_environment()
                            if hasattr(env_plugin, "is_network_environment")
                            else "method not found"
                        )
                        # The result's text is made inside the guard too.
                        flag_line = f"is_network_environment(): {network_flag}"
                    except Exception as exc:
                        # A debug line must not end the deployment.
                        self.logger.debug(f"is_network_environment() raised: {exc!r}")
                    else:
                        self.logger.debug(flag_line)
                    self.logger.debug(
                        f"isinstance(env_plugin, INetworkEnvironment): {isinstance(env_plugin, INetworkEnvironment)}"
                    )
                if isinstance(env_plugin, INetworkEnvironment):
                    deploying_plugin = env_plugin
                    # Emit deployment started event
                    if env_emitter:
                        env_emitter.emit_environment_deployment_started(
                            environment_id=env_plugin.name,
                            environment_name=self.test_name,
                            environment_type=env_plugin.__class__.__name__,
                            services=service_names,
                            deployment_config={"test_case": self.test_name},
                        )
                    self.logger.info(
                        f"Deploying services with {env_plugin.__class__.__name__}"
                    )

                    environment = env_plugin.__class__.__name__
                    for service_manager in self.service_managers:
                        if hasattr(
                            service_manager, "notify_service_deployment_started"
                        ):
                            service_manager.notify_service_deployment_started(
                                environment=environment,
                                deployment_config={"test_case": self.test_name},
                            )

                    try:
                        deployment_start_time = time.time()

                        # Run the services
                        env_plugin.run()

                        deployment_duration = time.time() - deployment_start_time
                        for service_manager in self.service_managers:
                            if hasattr(
                                service_manager, "notify_service_deployment_completed"
                            ):
                                service_manager.notify_service_deployment_completed(
                                    environment=environment,
                                    ports=getattr(service_manager, "ports", None),
                                    deployment_details={
                                        "duration_seconds": deployment_duration
                                    },
                                )

                    except Exception as e:
                        self.logger.error(f"Failed to deploy services: {e}")
                        for service_manager in self.service_managers:
                            if hasattr(
                                service_manager, "notify_service_deployment_failed"
                            ):
                                service_manager.notify_service_deployment_failed(
                                    environment=environment,
                                    error_message=str(e),
                                    error_type=type(e).__name__,
                                )
                        raise

                    # The services run and are reported: an error from here on
                    # is the environment's, and reports none of them as failed.
                    reported_plugin = env_plugin
                    successful_deployment = True
                    if env_plugin.__class__.__name__ not in deployed_environments:
                        deployed_environments.append(env_plugin.__class__.__name__)

                    deployed_services_dict = {
                        name: "deployed" for name in service_names
                    }
                    self.logger.info("Services deployed successfully")

                    # Emit deployment completed event immediately after successful deployment
                    if env_emitter:
                        self.logger.debug(
                            f"Emitting deployment_completed event for {env_plugin.__class__.__name__}"
                        )
                        env_emitter.emit_environment_deployment_completed(
                            environment_id=env_plugin.name,
                            environment_name=self.test_name,
                            environment_type=env_plugin.__class__.__name__,
                            success=True,
                            deployed_services=deployed_services_dict,
                            duration=deployment_duration,
                            deployment_details={
                                "service_count": len(self.service_managers)
                            },
                        )
                        self.logger.debug(
                            "deployment_completed event emitted successfully"
                        )
                    else:
                        self.logger.warning(
                            "No environment emitter available to emit deployment_completed event"
                        )
                    # Deployed and reported: a later error is not this one's.
                    deploying_plugin = None

            # Every network environment deployed: the test environment is ready
            if env_emitter and successful_deployment:
                network_env_type = self.test_config.network_environment.type
                env_emitter.emit_environment_ready(
                    environment_id=f"{network_env_type}_{self.test_name}",
                    environment_name=self.test_name,
                    environment_type=network_env_type,
                    readiness_checks={
                        "deployed_services": list(service_names),
                        "environments": deployed_environments,
                    },
                )

        except Exception as e:
            # The test's report shows this line when it is the log's first error
            if deploying_plugin is not None and deploying_plugin is reported_plugin:
                self.logger.error(f"Environment deployment failed: {e}")
            else:
                self.logger.error(f"Service deployment failed: {e}")
            # Emit deployment failed event
            if env_emitter and deploying_plugin is not None:
                failed_services = list(service_names.keys()) if service_names else []
                env_emitter.emit_environment_deployment_failed(
                    environment_id=deploying_plugin.name,
                    environment_name=self.test_name,
                    environment_type=deploying_plugin.__class__.__name__,
                    error_message=str(e),
                    error_type=type(e).__name__,
                    failed_services=failed_services,
                    error_details={},
                )
            raise

    def get_service_names_and_metadata(self) -> Dict[str, Dict[str, Any]]:
        """Get service names and metadata for deployment.

        Returns:
            Dict[str, Dict[str, Any]]: The metadata of each service, by its name: the
            service type, the implementation, its feature flags (``"features"``, from
            ``get_supported_features()``) and its config
        """
        service_metadata = {}

        for s in self.service_managers:
            service_name = s.service_name

            # Safely get service type - handle both enum and string cases
            service_type = None
            if hasattr(s, "get_service_type"):
                service_type = s.get_service_type()
            elif hasattr(s, "service_config_to_test") and hasattr(
                s.service_config_to_test, "implementation"
            ):
                impl_type = s.service_config_to_test.implementation.type
                # Handle both enum (with .value) and string cases
                if hasattr(impl_type, "value"):
                    service_type = impl_type.value
                else:
                    service_type = str(impl_type)
            else:
                service_type = "unknown"

            # Safely get implementation name
            implementation = None
            if hasattr(s, "get_implementation_name"):
                implementation = s.get_implementation_name()
            elif hasattr(s, "service_config_to_test") and hasattr(
                s.service_config_to_test, "implementation"
            ):
                implementation = s.service_config_to_test.implementation.name
            else:
                implementation = "unknown"

            service_metadata[service_name] = {
                "service_type": service_type,
                "implementation": implementation,
                "features": s.get_supported_features(),
                "config": {
                    "test_case": self.test_name,
                    "protocol": (
                        s.service_config_to_test.protocol.name
                        if hasattr(
                            getattr(s, "service_config_to_test", None), "protocol"
                        )
                        else "unknown"
                    ),
                },
            }

        return service_metadata
