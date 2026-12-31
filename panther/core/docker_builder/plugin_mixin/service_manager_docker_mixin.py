"""Docker mixin for service managers."""

import re
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Iterable, Iterator, Optional

from docker.errors import DockerException
from docker.errors import NotFound as DockerNotFound

from panther.config.core.utils.sensitive_keys import mask_sensitive
from panther.core.command_processor.mixins import CommandEventMixin
from panther.core.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.docker_operations_mixin import (
    DockerOperationsMixin,
)
from panther.core.docker_builder.tag_generator import (
    declared_build_args,
    effective_source_repository,
)
from panther.core.exceptions.fast_fail import DockerBuildException

if TYPE_CHECKING:
    from panther.plugins.plugin_manager import PluginManager


class ServiceManagerDockerMixin(DockerOperationsMixin, CommandEventMixin):
    """Complete Docker mixin for service managers.

    Combines all Docker-related functionality and integrates with
    the service manager patterns in PANTHER.

    Now unified to use only DockerBuilder for all Docker operations,
    eliminating the previous duplication between DockerUtils and DockerBuilder.
    """

    def __init__(self, *args, **kwargs):  # noqa: D107
        super().__init__(*args, **kwargs)
        # Initialize Docker-related attributes
        self._docker_prepared = False

    def prepare(self, plugin_manager: Optional["PluginManager"] = None) -> None:
        """Unified prepare method using only DockerBuilder.

        This method now exclusively uses DockerBuilder for all Docker operations,
        eliminating the previous dual-path complexity.

        Args:
            plugin_manager: Optional plugin manager for Docker operations
        """
        self.logger.debug(
            f"Preparing Docker environment for {self.__class__.__name__} with plugin_manager: {plugin_manager}"
        )
        if self._docker_prepared:
            self.logger.debug(
                f"Docker image already prepared for {self.__class__.__name__}"
            )
            return

        # Emit preparation started event
        self.notify_service_event(
            "preparation_started",
            service_id=getattr(self, "implementation_name", "unknown"),
            service_name=getattr(self, "service_name", "unknown"),
            details={
                "operation": "docker_build",
                "test_case": self.get_test_context() or "unknown_test",
            },
        )

        try:
            # Ensure Docker is available
            self.ensure_docker_available()

            # Use plugin_manager if available for service-specific builds
            # Build base image only once per experiment, and never for a
            # service that uses a prebuilt image (build_from_source: false)
            if self._builds_from_source():
                self._ensure_base_image_built(plugin_manager)
            # Build service-specific image (or look up the prebuilt one)
            self._generate_service_docker_image(plugin_manager)
            # Mark as prepared
            self._docker_prepared = True

            # Emit preparation completed event
            self.notify_service_event(
                "preparation_completed",
                service_id=getattr(self, "implementation_name", "unknown"),
                service_name=getattr(self, "service_name", "unknown"),
                details={
                    "operation": "docker_build",
                    "test_case": self.get_test_context() or "unknown_test",
                },
            )

        except Exception as e:
            self.notify_service_event(
                "preparation_failed",
                service_id=getattr(self, "implementation_name", "unknown"),
                service_name=getattr(self, "service_name", "unknown"),
                details={
                    "operation": "docker_build",
                    "error": str(e),
                    "test_case": self.get_test_context() or "unknown_test",
                },
            )
            raise

    def _ensure_base_image_built(
        self,
        plugin_manager: "PluginManager",
        service_platform: Optional[str] = None,
    ) -> None:
        """Build base image only once per experiment session.

        Args:
            plugin_manager: Plugin manager for Docker operations
            service_platform: The platform a service's build that is about to
                start is for, when it is not the target platform. That build
                needs the base image of its own platform: it is built only when
                it is missing.
        """
        # The runtime mode of the service's own image, which starts from it
        runtime_mode = self._service_runtime_mode(plugin_manager)

        self.logger.debug(
            f"Ensuring base Docker image is built with runtime_mode='{runtime_mode}' and global_config='{getattr(self, 'global_config', None)}'"
        )
        # Build base image tag using docker_builder's tag generation logic
        docker_builder = DockerBuilder.get_instance(
            global_config=getattr(self, "global_config", None),
            experiment_context=getattr(plugin_manager, "experiment_context", None),
        )

        def tag_for(platform: str) -> str:
            # Use docker_builder's tag generation for consistency
            return docker_builder.generate_image_tag(
                impl_name="panther_base_service",
                version="",
                tag_version="latest",
                build_mode="",  # Base image uses default build mode
                runtime_mode=runtime_mode,
                target_platform=platform,
            )

        base_image_tag = tag_for(
            service_platform or docker_builder.get_target_platform()
        )

        force_build = False
        if (
            hasattr(self, "global_config")
            and self.global_config
            and hasattr(self.global_config, "docker")
            and self.global_config.docker
        ):
            force_build = getattr(
                self.global_config.docker, "force_build_docker_image", False
            )

        is_there = (
            not force_build or DockerBuilder.was_built_this_session(base_image_tag)
        ) and self._image_is_present(docker_builder, base_image_tag)

        if not is_there:
            # Imported here, so that loading this module does not load the services
            import panther.plugins.services as services_package

            # Select appropriate Dockerfile based on BuildKit availability
            services_dir = Path(services_package.__file__).parent
            base_dockerfile = self._select_optimal_dockerfile(services_dir)

            if service_platform is None:
                # The name the build gives: the one of the platform it is for
                base_image_tag = tag_for(
                    docker_builder.get_effective_build_platform(base_dockerfile)
                )
                is_there = (
                    not docker_builder.config_forces_builds()
                    or DockerBuilder.was_built_this_session(base_image_tag)
                ) and self._image_is_present(docker_builder, base_image_tag)

        if is_there:
            self.logger.info(
                f"Base Docker image verified and exists, skipping build: {base_image_tag}"
            )
            return

        self.logger.info(
            f"Building base Docker image with runtime_mode='{runtime_mode}' (once per experiment)"
        )
        self.emit_docker_build_started(
            "panther/plugins/services/Dockerfile",
            (
                f"panther_base_service_{runtime_mode}"
                if runtime_mode != "minimal"
                else "panther_base_service"
            ),
        )

        try:
            self.logger.debug(
                f"Using Dockerfile at {base_dockerfile} for base image build with runtime_mode='{runtime_mode}'"
            )

            # Build the base image using correct parameters for build_image with runtime mode
            docker_builder.build_image(
                impl_name="panther_base_service",
                version="",
                dockerfile_path=base_dockerfile,
                context_path=base_dockerfile.parent,
                config={
                    "build_mode": "",  # Base image uses default build mode
                    "runtime_mode": runtime_mode,
                },  # Pass both modes to ensure consistent tag generation
                tag_version="latest",
            )
            self.emit_docker_build_completed("panther_base_service", True)
            self.logger.info("Base Docker image built successfully")
        except Exception as e:
            # For error case, emit failed event with proper parameters
            self.emit_docker_build_completed("panther_base_service", False)
            self.logger.error(f"Failed to build base Docker image: {str(e)}")
            raise

    def _generate_service_docker_image(self, plugin_manager: "PluginManager") -> None:
        """Build service-specific image using plugin manager.

        Args:
            plugin_manager: Plugin manager for Docker operations
        """
        if not hasattr(self, "implementation_name"):
            self.logger.warning(
                "No implementation_name attribute, skipping service image build"
            )
            return
        # Get version from protocol, not implementation
        protocol_version = getattr(
            self.service_config_to_test.protocol, "version", None
        )

        # Load version configuration from YAML file
        commit = "master"
        dependencies = None

        if protocol_version:
            commit, dependencies = self.load_version_config()

        # Extract build_mode for 3-stage architecture
        if hasattr(self, "get_build_mode"):
            # Use the service's get_build_mode method if available
            build_mode = self.get_build_mode()
            self.logger.debug(f"Using build_mode from get_build_mode: '{build_mode}'")
        else:
            # Service do not implement get_build_mode, use default
            build_mode = ""
            self.logger.debug(
                "No get_build_mode method found, using default build_mode: 'default'"
            )

        # Extract z3_source for Z3 build strategy (local submodule vs pip)
        z3_source = "local"  # Default: build from submodule
        if hasattr(self, "get_z3_source"):
            z3_source = self.get_z3_source()
            self.logger.debug(f"Using z3_source from get_z3_source: '{z3_source}'")

        # Extract runtime_mode for 3-stage architecture support
        runtime_mode = self._service_runtime_mode(plugin_manager)

        # Use clean version (without build_mode suffix) - Docker builder will handle mode differentiation
        base_version = protocol_version or "latest"

        gc = getattr(self, "global_config", None)

        # Resolve per-service docker overrides
        from panther.config.core.models.global_config import resolve_docker_build_config

        service_docker_override = getattr(self.service_config_to_test, "docker", None)
        resolved_docker = None
        if gc and hasattr(gc, "docker") and gc.docker:
            resolved_docker = resolve_docker_build_config(
                gc.docker, service_docker_override, logger=self.logger
            )
            self.logger.debug(
                "Resolved Docker build config for service %s: %s",
                self.implementation_name,
                mask_sensitive(resolved_docker),
            )

        self.logger.debug(
            f"Preparing service {self.implementation_name} with version {base_version} (build_mode: '{build_mode}', runtime_mode: '{runtime_mode}' and global config: '{gc}' )"
        )

        dockerfile_path = getattr(self, "docker_file_path", "Unknown")
        docker_builder = DockerBuilder.get_instance(
            global_config=gc,
            experiment_context=getattr(plugin_manager, "experiment_context", None),
        )

        # A service's source_repository reaches the build as SOURCE_REPOSITORY
        # and gives its image its own tag; unset, the tag and build arguments
        # stay as they are. A SOURCE_REPOSITORY in the build_args that reach
        # the builder counts too, as the builder counts it.
        source_repository = effective_source_repository(
            getattr(self.service_config_to_test, "source_repository", None),
            (resolved_docker or {}).get("build_args"),
        )
        # gdb's debug_symbols and optimization_level, when gdb's wrapper runs
        # on this service and its build file takes them; they reach the build
        # as DEBUG_CFLAGS and give the image its own tag.
        debug_cflags = self._gdb_compile_flags(plugin_manager, resolved_docker)
        # The user's build arguments that the build file takes give the image its
        # own tag too; the builder names the image it builds by the same method.
        build_args = {}
        if (resolved_docker or {}).get("build_args"):
            build_file = self._service_build_file(plugin_manager, resolved_docker)
            if build_file is not None:
                build_args = docker_builder.build_args_in_name(
                    build_file.with_name("Dockerfile"), resolved_docker
                )

        def tag_for(
            platform: str, flags: str = debug_cflags, arguments: dict = build_args
        ) -> str:
            # Generate expected image tag for checking if image exists
            # (Note: Docker builder will generate the actual tag during build)
            return docker_builder.generate_image_tag(
                impl_name=self.implementation_name,
                version=base_version,
                tag_version="latest",
                build_mode=build_mode,
                runtime_mode=runtime_mode,
                target_platform=platform,
                z3_source=z3_source,
                source_repository=source_repository,
                debug_cflags=flags,
                build_args=arguments,
            )

        def platform_of_the_build() -> str:
            build_file = self._service_build_file(plugin_manager, resolved_docker)
            if build_file is not None and not build_file.exists():
                build_file = None  # a prebuilt image's plugin may have no Dockerfile
            return docker_builder.get_effective_build_platform(build_file)

        def image_of_the_run() -> str:
            # The image built, or found, can be the one for the machine's
            # platform. The run then goes on with the target platform's, if
            # there is one. That was asked above, unless the build is forced
            if (
                expected_image_tag != target_image_tag
                and not target_was_asked_for
                and self._image_is_present(docker_builder, target_image_tag)
            ):
                if not is_there:  # said where it is built, so once in a run
                    self.logger.warning(
                        "The run uses the image %s, which was there before, and "
                        "not %s, which PANTHER builds now. To replace the old one, "
                        "force a build with Buildx installed and the global "
                        "docker.use_buildx: true, or remove it: docker rmi %s",
                        target_image_tag,
                        expected_image_tag,
                        target_image_tag,
                    )
                return target_image_tag
            return expected_image_tag

        # An image is asked for under the target platform's name first. Without
        # Buildx a build is for the machine's own platform and named after it:
        # that name comes second.
        target_platform = docker_builder.get_target_platform()
        expected_image_tag = target_image_tag = tag_for(target_platform)

        if not self._builds_from_source():

            def tags_for(platform: str) -> Dict[str, Dict[str, str]]:
                # A prebuilt image built without gdb's flags or without the
                # build arguments still serves.
                flags = {
                    "gdb's compile flags": "the flags (debug_symbols, "
                    "optimization_level)"
                }
                names = ", ".join(sorted(build_args))
                arguments = {"its build arguments": f"the build arguments ({names})"}
                tags = {tag_for(platform): {}}
                # The tag is there already when the service has no such part
                tags.setdefault(tag_for(platform, ""), flags)
                tags.setdefault(tag_for(platform, arguments={}), arguments)
                tags.setdefault(tag_for(platform, "", {}), {**flags, **arguments})
                return tags

            def prebuilt_tags() -> Iterator[Dict[str, Dict[str, str]]]:
                yield tags_for(target_platform)
                platform = platform_of_the_build()
                if platform != target_platform:
                    yield tags_for(platform)

            self._use_prebuilt_service_image(
                docker_builder,
                prebuilt_tags(),
                str(dockerfile_path),
                runtime_mode,
                build_mode,
                z3_source,
            )
            return

        if source_repository:
            self._warn_when_no_repository_is_cloned(
                self._service_build_file(plugin_manager, resolved_docker)
            )

        if build_args:
            self.logger.info(
                "The image of %s is named after its build arguments: %s",
                self.implementation_name,
                ", ".join(sorted(build_args)),
            )

        # Check if we should force build (use resolved per-service config if available)
        force_build = False
        if resolved_docker is not None:
            force_build = resolved_docker.get("force_build_docker_image", False)
        elif (
            hasattr(self, "global_config")
            and self.global_config
            and (hasattr(self.global_config, "docker") and self.global_config.docker)
        ):
            force_build = getattr(
                self.global_config.docker, "force_build_docker_image", False
            )
        self.logger.debug(
            f"Force build flag is set to {force_build} for service {self.implementation_name}"
        )
        target_was_asked_for = not force_build or DockerBuilder.was_built_this_session(
            target_image_tag
        )
        is_there = target_was_asked_for and self._image_is_present(
            docker_builder, target_image_tag
        )
        if not is_there:
            build_platform = platform_of_the_build()
            expected_image_tag = tag_for(build_platform)
            is_there = (
                not docker_builder.config_forces_builds(resolved_docker)
                or DockerBuilder.was_built_this_session(expected_image_tag)
            ) and self._image_is_present(docker_builder, expected_image_tag)

        if is_there:
            self.logger.info(
                f"Service Docker image verified and exists, skipping build: {expected_image_tag}"
            )
            # Set runtime_mode even when using cached image (for docker-compose template)
            self.runtime_mode = runtime_mode
            self.build_mode = docker_builder.validate_build_mode_for_architecture(
                build_mode
            )
            self.z3_source = z3_source
            self.docker_image_tag = image_of_the_run()
            self.emit_docker_build_completed(expected_image_tag, True)
            return

        if build_platform != target_platform:
            self._ensure_base_image_built(plugin_manager, build_platform)

        self.logger.info(f"Building service Docker image: {expected_image_tag}")

        self.emit_docker_build_started(str(dockerfile_path), expected_image_tag)

        try:
            # Determine the correct base image using consistent tag generation
            if dependencies is not None:
                version_dict = {
                    "dependencies": dependencies,
                    "version": base_version,
                    "commit": commit,
                    "build_mode": build_mode,
                    "runtime_mode": runtime_mode,
                    "z3_source": z3_source,
                }
            else:
                version_dict = {
                    "version": base_version,
                    "build_mode": build_mode,
                    "runtime_mode": runtime_mode,
                    "z3_source": z3_source,
                }
            if source_repository:
                version_dict["source_repository"] = source_repository
            if debug_cflags:
                version_dict["debug_cflags"] = debug_cflags
            # Pass resolved per-service docker overrides to build_image()
            if resolved_docker is not None:
                version_dict["resolved_docker"] = resolved_docker
                self.logger.debug(
                    "Passing resolved per-service Docker config to build_image: %s",
                    mask_sensitive(resolved_docker),
                )
            self.runtime_mode = runtime_mode
            self.build_mode = self.docker_builder.validate_build_mode_for_architecture(
                build_mode
            )
            self.z3_source = z3_source
            self.docker_image_tag = image_of_the_run()
            self.logger.debug(
                "Using version configuration for Docker build: %s",
                mask_sensitive(version_dict),
            )

            plugin_info = plugin_manager.get_plugin(self.implementation_name)
            if (
                not plugin_info
                or not hasattr(plugin_info, "path")
                or not plugin_info.path
            ):
                raise ValueError(
                    f"Could not find plugin directory for {self.implementation_name}"
                )

            plugin_dir = (
                Path(plugin_info.path).parent
                if Path(plugin_info.path).is_file()
                else Path(plugin_info.path)
            )
            dockerfile_path = plugin_dir / "Dockerfile"

            actual_image_tag = docker_builder.build_image(
                impl_name=self.implementation_name,
                version=base_version,
                dockerfile_path=dockerfile_path,
                context_path=plugin_dir,
                config=version_dict,
                tag_version="latest",
            )

            # Use the actual image tag returned by docker_builder (which includes modes)
            final_image_tag = actual_image_tag or expected_image_tag
            self.emit_docker_build_completed(final_image_tag, True)
            self.logger.info(
                f"Service Docker image {final_image_tag} built successfully"
            )
        except Exception as e:
            self.emit_docker_build_completed(expected_image_tag, False)
            self.logger.error(f"Failed to build service image: {str(e)}")
            raise

    def _builds_from_source(self) -> bool:
        """Return the service's ``build_from_source`` setting (default True)."""
        return bool(
            getattr(
                getattr(self, "service_config_to_test", None),
                "build_from_source",
                True,
            )
        )

    def _use_prebuilt_service_image(
        self,
        docker_builder: DockerBuilder,
        image_tags: Iterable[Dict[str, Dict[str, str]]],
        dockerfile: str,
        runtime_mode: str,
        build_mode: str,
        z3_source: str,
    ) -> None:
        """Use an image already present locally instead of building one.

        Called when the service sets ``build_from_source: false``. The image is
        the service's ``docker_image`` when set, else the first of ``image_tags``
        that is present. Nothing is built, even when ``force_build_docker_image``
        is set. When a tag carries gdb's compile flags or build arguments and is
        not present, an image built without them is used if it is, with a WARNING
        that says what does not apply.

        Args:
            docker_builder: DockerBuilder instance for image lookups.
            image_tags: For each platform a build of this service can be for,
                in the order they are asked for: the image's tag first, then the
                tags of the same image built with less. Each tag comes with what
                its image lacks: the lacking part, and the settings that then do
                not apply.
            dockerfile: The service's Dockerfile path, named in the error.
            runtime_mode: Runtime mode recorded for the compose template.
            build_mode: Build mode recorded for the compose template.
            z3_source: Z3 source recorded for the compose template.

        Raises:
            DockerBuildException: If the image is not present locally.
        """
        docker_image = getattr(self.service_config_to_test, "docker_image", None)
        if docker_image:
            image_tags = [{docker_image: {}}]

        missing = []
        for tags in image_tags:
            full_tag = next(iter(tags))
            image_tag = next(
                (tag for tag in tags if self._image_is_present(docker_builder, tag)),
                None,
            )
            if image_tag is not None:
                if tags[image_tag]:
                    self.logger.warning(
                        "Image '%s' with %s is not present locally; using '%s' for "
                        "%s: %s do not apply",
                        full_tag,
                        " and ".join(tags[image_tag]),
                        image_tag,
                        self.implementation_name,
                        " and ".join(tags[image_tag].values()),
                    )
                break
            missing.append(full_tag)
        else:
            also = "".join(f", nor is '{tag}'" for tag in missing[1:])
            raise DockerBuildException(
                f"build_from_source is false for {self.implementation_name}, "
                f"but image '{missing[0]}' is not present locally{also}: build or "
                "pull it first, or set build_from_source to true",
                image_name=missing[0],
                dockerfile=dockerfile,
            )
        self.logger.info(
            f"Using prebuilt Docker image {image_tag} for {self.implementation_name} "
            "(build_from_source is false)"
        )
        self.runtime_mode = runtime_mode
        self.build_mode = docker_builder.validate_build_mode_for_architecture(
            build_mode
        )
        self.z3_source = z3_source
        self.docker_image_tag = image_tag
        self.emit_docker_build_completed(image_tag, True)

    def load_version_config(self):  # noqa: D102
        commit = ""
        dependencies = []
        try:
            # Use direct access to service_config_to_test
            self.logger.debug(
                f"Using direct access to service_config_to_test for {self.implementation_name}"
            )
            if hasattr(self.service_config_to_test, "implementation") and hasattr(
                self.service_config_to_test.implementation, "version_config"
            ):
                if (
                    version_config := self.service_config_to_test.implementation.version_config
                ):
                    # Use summarizer for concise config logging
                    from panther.core.utils import log_omega_config_summary

                    log_omega_config_summary(
                        self.logger,
                        "Found version_config in service_config",
                        version_config,
                    )
                    commit = version_config.get("commit", "")
                    dependencies = version_config.get("dependencies", [])
                    self.logger.debug(f"Extracted commit: {commit}")
                    self.logger.debug(
                        f"Extracted dependencies: {mask_sensitive(dependencies)}"
                    )
                else:
                    self.logger.warning(
                        "version_config is empty for %s, using defaults",
                        self.implementation_name,
                    )
            else:
                self.logger.warning(
                    "No version_config found in service_config_to_test for %s. "
                    "Using defaults (commit='', dependencies=[]).",
                    self.implementation_name,
                )
        except Exception as e:
            if (
                hasattr(self, "service_config_to_test")
                and hasattr(
                    getattr(self, "service_config_to_test", None), "implementation"
                )
                and hasattr(
                    getattr(
                        getattr(self, "service_config_to_test", None),
                        "implementation",
                        None,
                    ),
                    "version_config",
                )
            ):
                self.logger.error(
                    "version_config exists for %s but failed to parse: %s. "
                    "Using defaults, but build results may be invalid.",
                    self.implementation_name,
                    e,
                    exc_info=True,
                )
            else:
                self.logger.warning(
                    "Failed to load version config for %s: %s. "
                    "Using defaults (commit='', dependencies=[]).",
                    self.implementation_name,
                    e,
                )

        return commit, dependencies

    def _image_is_present(self, docker_builder: DockerBuilder, image_tag: str) -> bool:
        """Return whether an image is there under ``image_tag``, as Docker says."""
        return docker_builder.image_exists(image_tag) and self._verify_cached_image(
            docker_builder, image_tag
        )

    def _verify_cached_image(self, docker_builder, image_tag: str) -> bool:
        """Verify a cached image actually exists in the Docker daemon.

        Checks with the Docker API to avoid stale cache false positives.
        Invalidates the cache entry if the image is not found or verification fails.

        Args:
            docker_builder: DockerBuilder instance for API access
            image_tag: Docker image tag to verify

        Returns:
            True if the image exists and is verified, False otherwise.
        """
        try:
            docker_builder.client.images.get(image_tag)
            return True
        except DockerNotFound:
            self.logger.warning(
                "Cache reported image '%s' exists but Docker daemon "
                "reports not found. Invalidating cache entry and rebuilding.",
                image_tag,
            )
            docker_builder.image_cache.remove_image(image_tag)
            return False
        except DockerException as e:
            self.logger.warning(
                "Docker API verification failed for image '%s': %s. "
                "Invalidating cache entry and proceeding with build.",
                image_tag,
                e,
            )
            docker_builder.image_cache.remove_image(image_tag)
            return False
        except Exception as e:
            self.logger.error(
                "Unexpected error verifying image '%s': %s",
                image_tag,
                e,
                exc_info=True,
            )
            docker_builder.image_cache.remove_image(image_tag)
            return False

    def _service_build_file(
        self,
        plugin_manager: Optional["PluginManager"],
        resolved_docker: Optional[dict],
    ) -> Optional[Path]:
        """Return the build file a build of this service's image uses.

        Args:
            plugin_manager: Plugin manager that locates the service's plugin
                folder.
            resolved_docker: The service's resolved Docker config, or None.

        Returns:
            ``Dockerfile.buildkit`` when use_buildx is on and that file exists,
            else ``Dockerfile``, which need not exist; None when the plugin
            folder is not known.
        """
        if plugin_manager is None:
            return None
        plugin_info = plugin_manager.get_plugin(self.implementation_name)
        plugin_path = getattr(plugin_info, "path", None)
        if not isinstance(plugin_path, (str, Path)) or not plugin_path:
            return None
        plugin_dir = (
            Path(plugin_path).parent
            if Path(plugin_path).is_file()
            else Path(plugin_path)
        )
        if resolved_docker is not None:
            use_buildx = resolved_docker.get("use_buildx", True)
        else:
            docker_config = getattr(
                getattr(self, "global_config", None), "docker", None
            )
            use_buildx = bool(getattr(docker_config, "use_buildx", False))
        if use_buildx and (plugin_dir / "Dockerfile.buildkit").exists():
            return plugin_dir / "Dockerfile.buildkit"
        return plugin_dir / "Dockerfile"

    def _warn_when_no_repository_is_cloned(self, build_file: Optional[Path]) -> None:
        """Log a WARNING when the image's program does not come from a repository.

        A build file without ``ARG SOURCE_REPOSITORY`` ignores the repository that
        the user names, so the image holds the program it always holds.

        Args:
            build_file: The build file of the service's image, or None when it is
                not known; no warning is given then, or when it cannot be read.
        """
        if build_file is None:
            return
        try:
            text = build_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        if "SOURCE_REPOSITORY" not in declared_build_args(text):
            self.logger.warning(
                "source_repository has no effect on %s: its %s clones no such "
                "repository, so the program is the usual one",
                self.implementation_name,
                build_file.name,
            )

    def _gdb_compile_flags(
        self,
        plugin_manager: Optional["PluginManager"],
        resolved_docker: Optional[dict],
    ) -> str:
        """Return gdb's compile flags for this service's image, or ''.

        The flags come from the gdb entry whose wrapper runs on the service
        (``TestConfig.environment_wrapping``): ``-g`` when debug_symbols is
        true and ``-O<level>`` when optimization_level is set. They apply
        only when the build file the build will use
        (:meth:`_service_build_file`) declares ``ARG DEBUG_CFLAGS``. A build
        file without it runs the IUT as built, which one INFO line says.

        Args:
            plugin_manager: Plugin manager that locates the service's plugin
                folder; without one, no flags apply.
            resolved_docker: The service's resolved Docker config, or None.

        Returns:
            The space-separated flags, or '' when none apply.
        """
        from panther.config.core.models.experiment import TestConfig

        test_config = getattr(getattr(self, "test_case", None), "test_config", None)
        if not isinstance(test_config, TestConfig):
            return ""
        environment = test_config.environment_wrapping(
            getattr(self, "service_name", None)
        )
        if environment is None or environment.type != "gdb":
            return ""
        # gdb's own defaults, for an entry built without the loader.
        level = getattr(environment, "optimization_level", None)
        flags = " ".join(
            (["-g"] if getattr(environment, "debug_symbols", True) else [])
            + ([f"-{level}"] if level else [])
        )
        if not flags:
            return ""

        build_file = self._service_build_file(plugin_manager, resolved_docker)
        if build_file is None:
            return ""
        try:
            text = build_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if not re.search(r"^\s*ARG\s+DEBUG_CFLAGS\b", text, re.MULTILINE):
            self.logger.info(
                "%s's build file %s takes no compile flags: gdb runs it as built, "
                "without %s",
                self.implementation_name,
                build_file.name,
                flags,
            )
            return ""
        return flags

    def _service_runtime_mode(self, plugin_manager: Optional["PluginManager"]) -> str:
        """Return the runtime mode of this service's image and of its base image.

        Args:
            plugin_manager: Plugin manager that holds the execution
                environments' plugin metadata.

        Returns:
            The service's own ``runtime_mode`` when its config sets one, else
            the mode the execution environments that wrap it need.
        """
        own_mode = getattr(
            getattr(self, "service_config_to_test", None), "runtime_mode", None
        )
        if own_mode:
            self.logger.debug(f"Using runtime_mode from service config: '{own_mode}'")
            return own_mode
        return self._determine_runtime_mode_from_execution_environment(plugin_manager)

    def _determine_runtime_mode_from_execution_environment(
        self, plugin_manager: Optional["PluginManager"] = None
    ) -> str:
        """Return the largest runtime mode the environments on this service need.

        The environments are the entries of the test's configured list that
        wrap the service (``TestConfig.environments_wrapping``), and each
        entry's mode is the ``runtime_mode`` its plugin declares. An entry
        whose plugin is known but could not be created still counts: this
        reads the configured list, not the created environments. A type with
        no known plugin has no mode.

        Args:
            plugin_manager: Plugin manager that holds the plugins' metadata.

        Returns:
            "profile" when one of them needs it, else "debug" when one does,
            else "minimal"; also "minimal" without a plugin manager, and when
            the metadata cannot be read, which a DEBUG line says.
        """
        from panther.config.core.models.experiment import TestConfig

        test_config = getattr(getattr(self, "test_case", None), "test_config", None)
        if plugin_manager is None or not isinstance(test_config, TestConfig):
            return "minimal"
        service_name = getattr(self, "service_name", None)
        try:
            modes = {
                environment.type: getattr(
                    plugin_manager.get_plugin(environment.type), "runtime_mode", None
                )
                for environment in test_config.environments_wrapping(service_name)
            }
        except Exception as e:
            self.logger.debug(f"Error determining runtime mode: {e}")
            return "minimal"
        self.logger.debug(
            f"Runtime modes of the environments that wrap {service_name}: {modes}"
        )
        for mode in ("profile", "debug"):
            if mode in modes.values():
                return mode
        return "minimal"

    def _select_optimal_dockerfile(self, services_dir: Path) -> Path:
        """Select the optimal Dockerfile based on BuildKit availability and preference.

        Priority order:
        1. Dockerfile.buildkit (if BuildX available and should be used)
        2. Dockerfile (fallback)

        Args:
            services_dir: Directory containing Dockerfile variants

        Returns:
            Path: Path to the selected Dockerfile
        """
        docker_builder = DockerBuilder()

        buildkit_dockerfile = services_dir / "Dockerfile.buildkit"
        regular_dockerfile = services_dir / "Dockerfile"

        # Check if BuildX is available on the system
        if not docker_builder._check_buildx_available():
            self.logger.info("BuildX not available, using standard Dockerfile")
            return (
                regular_dockerfile
                if regular_dockerfile.exists()
                else buildkit_dockerfile
            )

        # Check if use_buildx is enabled in config (use self.global_config, not docker_builder)
        # Default to True only if config is not accessible (the model's own default)
        gc = getattr(self, "global_config", None)
        if gc is not None and hasattr(gc, "docker") and gc.docker is not None:
            use_buildx_config = getattr(gc.docker, "use_buildx", True)
            self.logger.debug(f"use_buildx from global_config: {use_buildx_config}")
        else:
            # No config available, default to buildkit (the model's use_buildx default)
            use_buildx_config = True
            self.logger.debug(
                "No global_config.docker available, defaulting use_buildx=True"
            )

        # Prefer Dockerfile.buildkit only if use_buildx is enabled in config
        if use_buildx_config and buildkit_dockerfile.exists():
            self.logger.debug(
                f"Selected BuildKit-optimized Dockerfile: {buildkit_dockerfile}"
            )
            return buildkit_dockerfile
        elif not use_buildx_config and regular_dockerfile.exists():
            self.logger.debug(
                f"Selected standard Dockerfile (use_buildx=False): {regular_dockerfile}"
            )
            return regular_dockerfile

        # Check if regular Dockerfile requires BuildKit features
        if regular_dockerfile.exists():
            requires_buildkit = docker_builder._dockerfile_requires_buildkit(
                regular_dockerfile
            )

            if requires_buildkit:
                self.logger.warning(
                    f"Dockerfile requires BuildKit features but no Dockerfile.buildkit found. "
                    f"BuildX will be forced for: {regular_dockerfile}"
                )

            self.logger.info(
                f"Selected standard Dockerfile (BuildKit required: {requires_buildkit}): {regular_dockerfile}"
            )
            return regular_dockerfile

        # If neither exists, fall back to regular Dockerfile path (will cause build error)
        self.logger.warning(
            f"No Dockerfile found in {services_dir}, using default path"
        )
        return regular_dockerfile
