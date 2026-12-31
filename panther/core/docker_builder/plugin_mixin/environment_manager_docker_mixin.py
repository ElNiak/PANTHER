"""Docker mixin for environment managers.

The localhost single-container and Shadow NS environments mix it in.
"""

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional

from panther.core.command_processor.mixins import CommandEventMixin
from panther.core.docker_builder.caching.docker_image_cache import (
    PANTHER_BUILT_LABEL,
    PANTHER_PROJECT_LABEL,
)
from panther.core.docker_builder.caching.docker_registry import (
    delete_earlier_build_record,
)
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.docker_operations_mixin import (
    DockerOperationsMixin,
)
from panther.core.exceptions.fast_fail import DockerComposeException
from panther.plugins.environments.network_environment.tester_build_sources import (
    tester_build_sources,
)

if TYPE_CHECKING:
    from panther.plugins.plugin_manager import PluginManager
    from panther.plugins.services.services_interface import IServiceManager


class StagedDockerMixin(DockerOperationsMixin, CommandEventMixin):
    """Docker mixin specifically for environment managers.

    The localhost single-container and Shadow NS environments mix it in. Only
    the first one builds the base service image: Shadow NS starts from the
    simulator's own image.

    Handles:
    - Building base service images
    - Building environment-specific images from generated Dockerfiles
    - Managing multi-stage builds that reference service images
    - Orchestrating multiple service images rather than building a single service

    This is distinct from ServiceManagerDockerMixin which handles individual service images.
    """

    # Whether this environment has its base image, and that image's tag
    _env_base_service_image_built = False
    _env_base_service_image_tag: Optional[str] = None
    _env_base_service_lock = threading.Lock()
    # The tag of each base image a forced build made for the running
    # experiment, by its name. Every test has an environment of its own, so
    # without it a forced build would run again for each test. The platform is
    # not part of it: an experiment has one, from its global configuration
    _env_base_service_built_tags: Dict[str, str] = {}

    def __init__(self, *args, **kwargs):
        """Initialize staged Docker mixin for environment managers."""
        super().__init__(*args, **kwargs)
        CommandEventMixin.__init__(self)

    def build_base_service_image(self, plugin_manager: "PluginManager") -> str:
        """Build the base service image from panther/plugins/services/Dockerfile.

        An image that is there under the name a plain build gives is used as it
        is, unless the config forces builds. A Buildx build always starts. A
        forced build happens once per experiment: a later environment of the
        same experiment uses the image while Docker still has it.

        Args:
            plugin_manager: Not read; the image is no plugin's.

        Returns:
            str: The tag the builder gives the image, on every call; the name
                ``<environment>_<version>`` when a build gives none.
        """
        with self._env_base_service_lock:
            if not self._env_base_service_image_built:
                # Use environment name for base image tag
                env_name = getattr(self, "env_name", "localhost_single_container")
                version = getattr(self, "docker_version", "v1")
                base_image_tag = f"{env_name}_{version}"

                if built_tag := self._image_built_by_this_experiment(base_image_tag):
                    self.logger.info(
                        "Base service image was built by this experiment, "
                        "skipping build: %s",
                        built_tag,
                    )
                    self._env_base_service_image_tag = built_tag
                    self._env_base_service_image_built = True
                    return built_tag

                self.logger.info("Building base service image (once per experiment)")
                self.emit_docker_build_started(
                    "panther/plugins/services/Dockerfile", base_image_tag
                )

                # Imported here, so that loading this module does not load the
                # services
                import panther.plugins.services as services_package

                base_dockerfile = Path(services_package.__file__).parent / "Dockerfile"

                try:
                    docker_builder = DockerBuilder.get_instance(
                        global_config=getattr(self, "global_config", None),
                        experiment_context=getattr(self, "experiment_context", None),
                    )
                    image_tag = None
                    if not docker_builder.config_forces_builds():
                        # The file build_image() takes says whether the build
                        # needs Buildx, and the platform the image is named after
                        build_file = base_dockerfile.with_name("Dockerfile.buildkit")
                        if not (
                            docker_builder.global_config.docker.use_buildx
                            and build_file.exists()
                        ):
                            build_file = base_dockerfile
                        if not docker_builder._should_use_buildx(build_file):
                            platform_of = docker_builder.get_effective_build_platform
                            image_tag = docker_builder.generate_image_tag(
                                impl_name=env_name,
                                version=version,
                                tag_version="latest",
                                target_platform=platform_of(build_file),
                            )
                    if image_tag and docker_builder.image_exists(image_tag):
                        self.logger.info(
                            f"Base service image exists, skipping build: {image_tag}"
                        )
                    else:
                        image_tag = docker_builder.build_image(
                            impl_name=env_name,
                            version=version,
                            dockerfile_path=base_dockerfile,
                            context_path=base_dockerfile.parent,
                            config={},
                        )
                    self._env_base_service_image_tag = image_tag or base_image_tag
                    self._env_base_service_image_built = True
                    if docker_builder.config_forces_builds():
                        self._env_base_service_built_tags[base_image_tag] = (
                            self._env_base_service_image_tag
                        )
                    self.emit_docker_build_completed(base_image_tag, True)
                    self.logger.info(f"Base service image ready: {base_image_tag}")
                    return self._env_base_service_image_tag
                except Exception as e:
                    self.emit_docker_build_completed(base_image_tag, False, str(e))
                    raise
            else:
                # Return the already built image tag
                return self._env_base_service_image_tag

    def _image_built_by_this_experiment(self, name: str) -> Optional[str]:
        """Return the tag of a base image that needs no second forced build.

        Args:
            name: The image's name, ``<environment>_<version>``.

        Returns:
            The tag, or None when this experiment forced no build of the image,
            when Docker no longer has it, and when Docker cannot be asked: the
            build that follows then meets the same error and reports it.
        """
        tag = self._env_base_service_built_tags.get(name)
        if tag is None:
            return None
        try:
            docker_builder = DockerBuilder.get_instance(
                global_config=getattr(self, "global_config", None),
                experiment_context=getattr(self, "experiment_context", None),
            )
            return tag if docker_builder.image_exists(tag) else None
        except Exception as e:
            self.logger.warning(
                "Could not look up base service image %s, building it again: %s",
                tag,
                e,
            )
            return None

    def ensure_service_images_available(
        self, services: List["IServiceManager"]
    ) -> Dict[str, str]:
        """Ensure all required service images are available.

        Returns:
            Dict[str, str]: Mapping of service_name to image_tag
        """
        service_images = {}
        for service in services:
            image_tag = getattr(service, "docker_image_tag", "")
            if not image_tag:
                service_name = getattr(service, "service_name", "unknown")
                self.logger.error(
                    "Service %s has no docker_image_tag set. "
                    "The experiment cannot proceed without all service images.",
                    service_name,
                )
                continue

            # Check if image exists
            check_cmd = ["docker", "images", "-q", image_tag]
            result = self.execute_command(check_cmd, timeout=10, check=False)

            if not result.stdout.strip():
                self.logger.warning(
                    f"Service image {image_tag} not found. It should have been built by the service manager."
                )
            else:
                self.logger.debug(f"Service image {image_tag} is available")

            service_images[service.service_name] = image_tag

        return service_images

    def build_environment_image(
        self,
        dockerfile_path: Path,
        image_name: str,
        context_path: Optional[Path] = None,
    ) -> None:
        """Build environment-specific Docker image from generated Dockerfile.

        Handles multi-stage builds properly. The image is labelled
        ``panther.built=true``, as every image PANTHER builds is. What a formal
        tester mounts from this computer is given as named build contexts, which
        the environment's Dockerfile template reads.

        Args:
            dockerfile_path: Path to the generated Dockerfile
            image_name: Name for the resulting image
            context_path: Build context path (defaults to dockerfile directory)

        Raises:
            DockerComposeException: The build fails, or a file or folder that a
                formal tester mounts is not on this computer.
            subprocess.TimeoutExpired: The build takes more than 600 seconds.
        """
        build_contexts = []
        services = getattr(self, "services_managers", None) or []
        for service_name, sources in tester_build_sources(services).items():
            for source in sources:
                place = Path(source.folder, source.path)
                if not place.exists():
                    # The class of a failed build, so that fast-fail ends the
                    # run here too. No command has run: it has no return code
                    raise DockerComposeException(
                        f"What service {service_name} mounts at {source.target} is "
                        f"not on this computer: {place}. The image of the test "
                        "cannot be built without it",
                        f"docker build -t {image_name} -f {dockerfile_path}",
                        -1,
                    )
                build_contexts += [
                    "--build-context",
                    f"{source.context}={source.folder}",
                ]

        self.logger.info(f"Building environment image: {image_name}")
        self.emit_docker_build_started(str(dockerfile_path), image_name)

        # Use dockerfile directory as context if not specified
        if context_path is None:
            context_path = dockerfile_path.parent

        build_cmd = [
            "docker",
            "build",
            "-t",
            image_name,
            "--label",
            f"{PANTHER_BUILT_LABEL}=true",
            "-f",
            str(dockerfile_path),
            *build_contexts,
            str(context_path),
        ]

        delete_earlier_build_record(self.logger)
        try:
            # Execute build with proper timeout for multi-stage builds
            result = self.execute_command(
                build_cmd,
                timeout=600,  # 10 minutes for complex multi-stage builds
                check=True,
            )

            self.emit_docker_build_completed(image_name, True)
            self.logger.info(f"Environment image {image_name} built successfully")

        except Exception as e:
            self.emit_docker_build_completed(image_name, False, str(e))
            self.logger.error(f"Failed to build environment image: {e}")
            raise

    def verify_dockerfile_ready(self, dockerfile_path: Path) -> bool:
        """Verify that a Dockerfile has been generated and contains valid FROM instructions.

        Args:
            dockerfile_path: Path to the Dockerfile to verify

        Returns:
            bool: True if Dockerfile is valid, False otherwise
        """
        if not dockerfile_path.exists():
            self.logger.error(f"Dockerfile not found: {dockerfile_path}")
            return False

        try:
            with open(dockerfile_path, "r") as f:
                content = f.read()

            # Check for empty FROM instructions
            if "FROM " in content and "FROM  " in content:
                self.logger.error("Dockerfile contains empty FROM instructions")
                return False

            # Check that we have at least one valid FROM
            from_count = content.count("FROM ")
            if from_count == 0:
                self.logger.error("Dockerfile contains no FROM instructions")
                return False

            self.logger.debug(
                f"Dockerfile verified with {from_count} FROM instructions"
            )
            return True

        except Exception as e:
            self.logger.error(f"Error verifying Dockerfile: {e}")
            return False

    @classmethod
    def reset_base_image_flag(cls) -> None:
        """Forget the base images built so far, for a new experiment.

        The experiment manager calls this when a run starts, not when the
        experiment is set up: another one may run in between. So a forced
        build happens once for each experiment of a process.
        """
        cls._env_base_service_image_built = False
        cls._env_base_service_image_tag = None
        # Emptied, not replaced: a subclass would get a record of its own
        cls._env_base_service_built_tags.clear()

    def get_environment_docker_run_command(
        self,
        image_name: str,
        container_name: str,
        command: Optional[str] = None,
        volumes: Optional[List[str]] = None,
        environment: Optional[Dict[str, str]] = None,
        ports: Optional[List[str]] = None,
        network: Optional[str] = None,
        user: Optional[str] = None,
        detach: bool = True,
        remove: bool = False,  # Environments typically don't auto-remove
    ) -> List[str]:
        """Generate a docker run command for environment containers.

        The container carries the label PANTHER's cleanups select by, with its
        own name as the value, so each container is a project of its own.

        Args:
            image_name: Docker image to run
            container_name: Name for the container
            command: Command to run in container
            volumes: Volume mappings
            environment: Environment variables
            ports: Port mappings
            network: Network to connect to
            user: User mapping (e.g., "1000:1000")
            detach: Run in background
            remove: Remove container after exit

        Returns:
            list: Docker run command as list of arguments
        """
        cmd = ["docker", "run"]

        if detach:
            cmd.append("-d")
        if remove:
            cmd.append("--rm")

        cmd.extend(["--name", container_name])
        cmd.extend(["--label", f"{PANTHER_PROJECT_LABEL}={container_name}"])

        if network:
            cmd.extend(["--network", network])

        if user:
            cmd.extend(["--user", user])

        # Add volumes
        for volume in volumes or []:
            cmd.extend(["-v", volume])

        # Add environment variables
        for key, value in (environment or {}).items():
            cmd.extend(["-e", f"{key}={value}"])

        # Add ports
        for port in ports or []:
            cmd.extend(["-p", port])

        # Add image
        cmd.append(image_name)

        # Add command if provided
        if command:
            cmd.extend(command.split() if isinstance(command, str) else command)

        return cmd
