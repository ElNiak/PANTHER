"""Docker Compose Output Management Module for PANTHER framework.

This module provides output management functionality for Docker Compose environments,
including certificate setup, file collection, and output registration.
"""

import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Set

from panther.config.core.utils.sensitive_keys import mask_json_strings
from panther.core.command_processor import masked_output
from panther.core.outputs.output_cleanup import walk_entries
from panther.core.outputs.output_environment_mixins import StandardOutputCollectorMixin
from panther.plugins.environments.execution_environment.command_generation_utils import (
    last_wrapping_environment,
)
from panther.plugins.environments.network_environment.certificate_pair import (
    make_the_pair,
    services_given_the_pair,
)
from panther.plugins.environments.network_environment.link_safe_copy import (
    place_file,
    remove_temporary_folder,
)
from panther.plugins.environments.network_environment.mixins import (
    SubprocessExecutorMixin,
)
from panther.plugins.services.services_interface import IServiceManager

# The execution environments whose reports are written once the command they wrap
# has ended. gperf_cpu is not among them: its profile stays empty for a command
# stopped from outside.
REPORTS_AFTER_THE_COMMAND = ("memcheck", "helgrind", "gdb", "gperf_heap")
# How long PANTHER waits, in all, for the reports it asks for
REPORT_WAIT_SECONDS = 30
# How long it waits between two looks at the start scripts' logs, and at the
# containers of the services it still waits for
LOG_PAUSE_SECONDS = 0.2
CONTAINER_PAUSE_SECONDS = 2
# What entrypoint.sh.jinja logs: when an attempt begins, when the image has no
# such tool, when the command starts, and, after STOP_LINE, what becomes of a
# request to stop that command
ATTEMPT_BEGINS = "] Current working directory: "
WITHOUT_ITS_TOOL = "not found. Falling back to direct execution."
COMMAND_STARTS = "] Running command: "
STOP_LINE = "] PANTHER's stop request: "
ENTRYPOINT_COMPLETE = "entrypoint complete"


def writes_reports_after_its_command(service: IServiceManager) -> bool:
    """Tell whether a service runs under a tool that reports once it has ended.

    Of several wrapping environments on one service only the last one runs, so
    only that one counts.

    Args:
        service: The service's manager, its execution environments set up.

    Returns:
        True for a service under Memcheck, Helgrind, gdb or gperf's heap
        profiler, which PANTHER asks to stop before its outputs are read.
    """
    return last_wrapping_environment(service) in REPORTS_AFTER_THE_COMMAND


class DockerComposeOutputManager:
    """Manages output operations for Docker Compose environments.

    This class handles:
    - Certificate generation and setup
    - Container output collection
    - Output file registration
    - Disk space validation

    Attributes:
        test_is_over: Whether the test's grades are given, or no longer
            come: the environment sets it when its teardown starts.
        stops_on_request: By service, whether its start script knows
            PANTHER's request to stop: the environment notes it when it
            has written that script.
        secret_bearing: The services' variables that take in a secret, which the
            saved copies hide: the environment notes them then too.
    """

    def __init__(
        self,
        output_dir: Path,
        logger: Optional[logging.Logger] = None,
        docker_executor: Optional[SubprocessExecutorMixin] = None,
        output_collector: Optional[StandardOutputCollectorMixin] = None,
    ):
        """Initialize the output manager.

        Args:
            output_dir: Base output directory for all file operations
            logger: Logger instance for output operations
            docker_executor: Docker command executor for container operations
            output_collector: Output collection mixin for registration
        """
        self.output_dir = (
            Path(output_dir) if not isinstance(output_dir, Path) else output_dir
        )
        self.logger = logger or logging.getLogger(self.__class__.__name__)
        self.docker_executor = docker_executor
        self.output_collector = output_collector
        self.test_is_over = False
        self.stops_on_request: Dict[str, bool] = {}
        self.secret_bearing: AbstractSet[str] = frozenset()
        # The services whose command was asked to stop, once per test
        self._asked_to_stop: Set[str] = set()
        # The services that ran when a collection asked for reports
        self._ran_at_the_request: Set[str] = set()
        # What the test's two collections have left of the wait for reports
        self._wait_left: float = REPORT_WAIT_SECONDS

    def services_given_certificates(
        self, services_managers: List[IServiceManager]
    ) -> List[str]:
        """Return the names of the services given PANTHER's certificate pair.

        A service, a tester included, is given the pair when it sets
        ``generate_new_certificates``. Without the setting it is given the
        pair when its run command names /opt/certs or a path in it and none
        of its volumes mounts on /opt/certs, on a path in it, or on /opt, or
        could once Docker Compose has expanded a variable in its path.

        Args:
            services_managers: The test's service managers.

        Returns:
            The service names, in the managers' order. A manager without a
            service config, or whose config is None, is not among them.
        """
        return [
            service.service_name
            for service in services_given_the_pair(
                services_managers, volumes_are_mounted=True
            )
        ]

    def setup_certificates(self, services_managers: List[IServiceManager]) -> None:
        """Generate the certificate pair when a service is given it.

        The pair is one self-signed certificate and its key, ``cert.pem`` and
        ``key.pem`` in the output directory's ``certs`` folder, which the
        compose file mounts at /opt/certs in the services that
        :meth:`services_given_certificates` names. A pair already there is
        kept, and when no service is named nothing is made.

        Args:
            services_managers: The test's service managers.

        Raises:
            RuntimeError: When openssl cannot be run, fails, or does not end
                within 30 seconds.
        """
        if not self.services_given_certificates(services_managers):
            self.logger.debug("No services require certificate generation")
            return

        make_the_pair(self.output_dir, self.logger)

    def copy_container_outputs_to_host(
        self, services_managers: List[IServiceManager]
    ) -> None:
        """Copy outputs from containers to host filesystem.

        A service's container is the one whose name is exactly the service's:
        a container whose name only contains it, such as ``ivy_client`` for
        ``client``, is not taken for it, so a service with no container of its
        own logs that its container was not found and is skipped.

        The files of a container's ``/app/logs`` are not copied: the compose
        file bind-mounts the service's ``logs/<service>/`` folder there, so
        they are already on the host.

        Because the container can write in that folder too, a file found in a
        container is never written through a link left there. ``docker cp``
        writes each file into a new temporary folder directly in the output
        directory, outside that folder, and the file is then moved to its place
        in ``logs/<service>/`` without following a link. A file whose place is
        a link, or lies below one, is not copied; a link at
        ``logs/<service>/`` itself, or above it, is followed. The move needs
        ``logs/<service>/`` to be on the file system of the output directory,
        as the folder PANTHER makes is; otherwise each file is named in a
        WARNING and not copied. The temporary folder is removed after each
        file, and one that cannot be removed is named in a WARNING.

        Besides the files found in the containers, this saves two files per
        service in ``logs/<service>/``: ``<service>.log`` holds what
        ``docker logs`` prints on its standard output (what it prints on its
        standard error is not saved there), with U+FFFD in place of a byte that
        is not valid UTF-8, and ``<service>_inspect.json`` holds ``docker
        inspect``. Both are UTF-8. Each of the two is written to a new temporary
        file in that folder and renamed over its name, which replaces the file
        or link a container may have left there, such as a ``<service>.log``
        its entrypoint created as root, instead of writing through it. The two
        saves therefore need the folder to be writable by the host user, as the
        folder PANTHER creates for the service is. Neither writes through an
        entry it finds at its temporary name, and each tries to remove the
        temporary file it created when it fails; one it cannot remove stays,
        is named in a WARNING of its own, and fails that service's later saves
        of the same file in the same process. Each save that fails logs a
        WARNING and does not stop the other. When the ``docker cp`` of a file
        found in a container exits non-zero, a WARNING names the file, the
        service, docker's exit code and, when it printed any, docker's
        standard error. A file that is not copied because of a link, because
        its path leads out of ``logs/<service>/``, because ``docker cp`` left
        something other than a regular file, or because it cannot be put in
        its place is named with its service in a WARNING, and the collection
        goes on with the next file.

        The container state that ``docker inspect`` reports is also handed to
        the service's manager, whose stopped event reports it, with the number
        of times Docker restarted the container, which the service health
        analysis reads. Each call that has a docker executor first clears the
        manager's earlier reading, so a service whose state this call cannot
        read reports none; without a docker executor the call reads and clears
        nothing. Only a container is inspected, never an image, network or
        volume of the same name.

        Args:
            services_managers: List of service managers to process
        """
        if not self.docker_executor:
            self.logger.warning("No docker executor available for output collection")
            return

        self.logger.info("Starting container output collection")

        for service in services_managers:
            self._record_container_state(service, None)
            service_name = service.service_name
            self.logger.debug(f"Processing outputs for service: {service_name}")

            # Check if container exists and is accessible
            try:
                result = self.docker_executor.execute_docker_command(
                    docker_args=[
                        "ps",
                        "-a",
                        "--filter",
                        f"name=^{service_name}$",
                        "--format",
                        "{{.Names}}",
                    ],
                    check=False,
                )
                container_check = (
                    result.stdout if hasattr(result, "stdout") else str(result)
                )
                container_names = [
                    line.strip() for line in (container_check or "").splitlines()
                ]
                if service_name not in container_names:
                    self.logger.warning(
                        f"Container {service_name} not found, skipping output collection"
                    )
                    continue
            except Exception as e:
                self.logger.warning(f"Failed to check container {service_name}: {e}")
                continue

            # Check if container is running (optional - we can copy from stopped containers too)
            try:
                result = self.docker_executor.execute_docker_command(
                    docker_args=[
                        "ps",
                        "--filter",
                        f"name=^{service_name}$",
                        "--format",
                        "{{.Names}}",
                    ],
                    check=False,
                )
                running_check = (
                    result.stdout if hasattr(result, "stdout") else str(result)
                )
                is_running = service_name in [
                    line.strip() for line in (running_check or "").splitlines()
                ]
                self.logger.debug(f"Container {service_name} running: {is_running}")
            except Exception as e:
                self.logger.debug(f"Could not check if {service_name} is running: {e}")

            # Create service output directory
            service_output_dir = self.output_dir / "logs" / service_name
            service_output_dir.mkdir(parents=True, exist_ok=True)

            # Define common output paths to check in containers. /app/logs is
            # not among them: the compose file bind-mounts service_output_dir
            # there, so its files are already on the host, and a copy would
            # only write each file onto itself.
            container_paths = [
                "/opt/logs",
                "/var/log",
                "/tmp",
                "/opt/output",
                "/output",
            ]

            # Try to copy outputs from each potential path
            for container_path in container_paths:
                try:
                    # Check if path exists in container
                    result = self.docker_executor.execute_docker_command(
                        docker_args=["exec", service_name, "ls", "-la", container_path],
                        check=False,
                    )
                    ls_result = (
                        result.stdout if hasattr(result, "stdout") else str(result)
                    )

                    if (
                        not ls_result
                        or "No such file" in ls_result
                        or result.returncode != 0
                    ):
                        continue

                    # List the regular files in the container path whose name
                    # ends in one of the suffixes; the parentheses make -type f
                    # apply to every name, not only to the first.
                    result = self.docker_executor.execute_docker_command(
                        docker_args=[
                            "exec",
                            service_name,
                            "find",
                            container_path,
                            "-type",
                            "f",
                            "(",
                            "-name",
                            "*.log",
                            "-o",
                            "-name",
                            "*.pcap",
                            "-o",
                            "-name",
                            "*.json",
                            "-o",
                            "-name",
                            "*.txt",
                            "-o",
                            "-name",
                            "*.out",
                            "-o",
                            "-name",
                            "*.err",
                            ")",
                        ],
                        check=False,
                    )
                    files_result = (
                        result.stdout if hasattr(result, "stdout") else str(result)
                    )

                    if not files_result or result.returncode != 0:
                        continue

                    # Copy each file found
                    files = [f.strip() for f in files_result.split("\n") if f.strip()]
                    for file_path in files[:20]:  # Limit to prevent overwhelming
                        if file_path and file_path != "No files found":
                            try:
                                # Create relative path for host destination
                                rel_path = file_path.replace(container_path, "").lstrip(
                                    "/"
                                )
                                if not rel_path:
                                    rel_path = Path(file_path).name

                                self._copy_container_file(
                                    service_name,
                                    file_path,
                                    service_output_dir,
                                    rel_path,
                                )

                            except Exception as e:
                                self.logger.debug(
                                    f"Error copying file {file_path}: {e}"
                                )
                                continue

                except Exception as e:
                    self.logger.debug(
                        f"Error processing path {container_path} in {service_name}: {e}"
                    )
                    continue

            # Also try to get container logs and inspection. The two saves are
            # independent, so a failed logs save does not lose the inspect JSON.
            try:
                # Get container logs
                logs_result = self.docker_executor.execute_docker_command(
                    docker_args=["logs", service_name], timeout=10, check=False
                )
                if (
                    logs_result
                    and hasattr(logs_result, "stdout")
                    and logs_result.stdout
                ):
                    # This file holds what `docker logs` prints on its standard
                    # output; what it prints on its standard error is not saved
                    # in this file. The entrypoint may have created it as root on
                    # the bind mount, so the host user cannot write it. The
                    # secrets a mask finds in it show placeholders, and so do the
                    # variables that take in a secret.
                    logs_file = self._save_by_rename(
                        service_output_dir,
                        f"{service_name}.log",
                        masked_output(
                            logs_result.stdout, secret_bearing=self.secret_bearing
                        ),
                        "logs",
                        service_name,
                    )
                    self.logger.debug(f"Saved container logs to {logs_file}")
            except Exception as e:
                self.logger.warning(
                    f"Could not save docker logs for {service_name}: {e}"
                )

            try:
                # Get container inspection
                inspect_result = self.docker_executor.execute_docker_command(
                    docker_args=["inspect", "--type", "container", service_name],
                    check=False,
                )
                if (
                    inspect_result
                    and hasattr(inspect_result, "stdout")
                    and inspect_result.stdout
                ):
                    self._record_container_state(service, inspect_result.stdout)
                    # The saved copy shows placeholders for the container's
                    # sensitive variables and those that take in a secret, and
                    # stays JSON.
                    inspect_file = self._save_by_rename(
                        service_output_dir,
                        f"{service_name}_inspect.json",
                        mask_json_strings(
                            inspect_result.stdout, secret_bearing=self.secret_bearing
                        ),
                        "inspect",
                        service_name,
                    )
                    self.logger.debug(f"Saved container inspection to {inspect_file}")

            except Exception as e:
                self.logger.warning(
                    f"Could not save docker inspect for {service_name}: {e}"
                )

        self.logger.info("Container output collection completed")

    def _copy_container_file(
        self,
        service_name: str,
        file_path: str,
        service_output_dir: Path,
        rel_path: str,
    ) -> None:
        """Copy one file of a container into its service's output folder.

        The container may still be running and can write in the service's
        output folder, so ``docker cp``, which follows a link it finds there,
        never writes in it: it writes into a new folder made for this file
        alone, and the file is then placed without following a link. A file
        that ``docker cp`` does not copy, or that cannot be placed, is named in
        a WARNING. What the docker executor raises, such as a timeout, reaches
        the caller once the new folder is removed.

        Args:
            service_name: The service, and the name of its container.
            file_path: The file's path in the container.
            service_output_dir: The service's output folder on the host.
            rel_path: Where the file goes, relative to ``service_output_dir``.
        """
        parts = Path(rel_path).parts
        if not parts or ".." in parts:
            self.logger.warning(
                f"Could not copy {file_path} from {service_name}: its path does "
                f"not name a file inside {service_output_dir}"
            )
            return
        host_dest = service_output_dir / rel_path

        # One folder per file: a copy may leave a link at its name, which the
        # copy of a second file of that name would write through.
        try:
            copy_dir = Path(tempfile.mkdtemp(prefix=".", dir=self.output_dir))
        except OSError as e:
            self.logger.warning(
                f"Could not copy {file_path} from {service_name}: no temporary "
                f"folder could be made for it: {e}"
            )
            return
        try:
            copied_file = copy_dir / Path(file_path).name

            # Copy file from container to host
            copy_result = self.docker_executor.execute_docker_command(
                docker_args=[
                    "cp",
                    f"{service_name}:{file_path}",
                    str(copied_file),
                ],
                check=False,
            )

            if copy_result.returncode != 0:
                error_output = copy_result.stderr.strip()
                self.logger.warning(
                    f"Could not copy {file_path} from "
                    f"{service_name}: docker cp exited "
                    f"{copy_result.returncode}"
                    + (f": {error_output}" if error_output else "")
                )
            elif not os.path.lexists(copied_file):
                self.logger.warning(f"Failed to copy {file_path}")
            elif not stat.S_ISREG(os.lstat(copied_file).st_mode):
                self.logger.warning(
                    f"Could not copy {file_path} from {service_name}: docker cp "
                    f"left something other than a regular file"
                )
            else:
                try:
                    place_file(copied_file, service_output_dir, parts)
                except OSError as e:
                    self.logger.warning(
                        f"Could not copy {file_path} from {service_name} to "
                        f"{host_dest}: {e.strerror or e}"
                    )
                else:
                    self.logger.debug(f"Copied {file_path} to {host_dest}")
        finally:
            remove_temporary_folder(
                copy_dir, f"copy {file_path} from {service_name}", self.logger
            )

    def _save_by_rename(
        self, folder: Path, file_name: str, text: str, kind: str, service_name: str
    ) -> Path:
        """Save text as a file by renaming a new temporary file over it.

        A container may have left a file it created as root, or a link, at the
        file's name in the bind-mounted folder, so the text is never written
        through what is there: it goes to ``.<file_name>.<pid>.tmp`` in the same
        (host-owned) folder, which is then renamed over the file. The container
        can write in this folder too, so the temporary file is created
        exclusively and never through a symlink: an entry already at its name
        fails the save and is left as it was. When the write or the rename
        fails, the temporary file is removed; one that cannot be removed fails
        the later saves of the same file in this process, so it is named in a
        WARNING of its own.

        Args:
            folder: The service's output folder, writable by the host user.
            file_name: The name of the file to save in ``folder``.
            text: What the file holds.
            kind: The save's name in the WARNING about a temporary file that
                cannot be removed, such as ``logs``.
            service_name: The service whose file is saved.

        Returns:
            The path of the saved file.

        Raises:
            OSError: When the temporary file cannot be created or written, or
                cannot be renamed over the file.
            ValueError: When the text cannot be encoded as UTF-8.
        """
        saved_file = folder / file_name
        tmp_file = folder / f".{file_name}.{os.getpid()}.tmp"
        tmp_fd = os.open(
            tmp_file,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o666,
        )
        replaced = False
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp_handle:
                tmp_handle.write(text)
            os.replace(tmp_file, saved_file)
            replaced = True
        finally:
            if not replaced:
                # The caller's WARNING names the write's or the rename's
                # error, never a failed removal's. A temporary file that
                # cannot be removed fails this service's later saves of the
                # same file, so it is named in a WARNING of its own.
                try:
                    tmp_file.unlink()
                except FileNotFoundError:
                    pass
                except OSError as removal_error:
                    self.logger.warning(
                        f"Could not remove the temporary {kind} file "
                        f"{tmp_file}: {removal_error}; later {kind} "
                        f"saves of {service_name} in this process "
                        f"fail while it stays"
                    )
        return saved_file

    def _record_container_state(
        self, service: IServiceManager, inspect_stdout: Optional[str]
    ) -> None:
        """Hand the container state in ``docker inspect`` output to its service.

        The state is the container's status, exit code and restart count.
        A service without a callable ``record_container_state`` is left alone.
        Output that is not a JSON list, holds no container (``[]``), has a
        first entry that is not an object with a ``State`` object, or has a
        ``State`` whose ``Status`` is missing, not text, empty or only
        whitespace logs a WARNING naming the service and the reason, and
        records that nothing was read, as ``None`` output does.

        A container that ran when this collection, or the one before it,
        asked for reports is recorded as running, even if it ended since:
        another service that ends because a command was stopped has not
        failed. The saved inspection shows what docker says.

        Args:
            service: The service manager whose container was inspected.
            inspect_stdout: What ``docker inspect --type container <service>``
                printed, or None to record that nothing was read.
        """
        record = getattr(service, "record_container_state", None)
        if not callable(record):
            return
        status, exit_code, restart_count = None, None, None
        if inspect_stdout is not None:
            try:
                containers = json.loads(inspect_stdout)
                if not isinstance(containers, list):
                    raise ValueError("it printed no list")
                if containers == []:
                    raise ValueError("it found no container")
                container = containers[0]
                state = container.get("State") if isinstance(container, dict) else None
                if not isinstance(state, dict):
                    raise ValueError("its container has no State object")
                if (
                    not isinstance(state.get("Status"), str)
                    or not state["Status"].strip()
                ):
                    raise ValueError("its State has no text Status")
                status, exit_code = state["Status"], state.get("ExitCode")
                # Docker prints the count beside State, not in it
                restart_count = container.get("RestartCount")
            except (
                ValueError,
                IndexError,
                KeyError,
                TypeError,
                AttributeError,
            ) as e:
                self.logger.warning(
                    f"Could not read the container state of {service.service_name} "
                    f"from docker inspect: {e}"
                )
        if status is not None and service.service_name in self._ran_at_the_request:
            status, exit_code = "running", None
        record(status, exit_code, restart_count)

    def _have_reports_written(self, services_managers: List[IServiceManager]) -> None:
        """Ask the commands under a reporting tool to stop, and wait for the reports.

        A tool of ``REPORTS_AFTER_THE_COMMAND`` writes its reports once its
        command has ended, and the teardown kills a command that still runs. So
        each running container whose command has started is sent USR1, once per
        test: its start script ends the command as the run timeout does, runs the
        post-run commands, logs that it is done and stays up. The wait ends when
        every start script has answered or its container is gone, and
        after ``REPORT_WAIT_SECONDS`` at the latest, which the test's two
        collections share; a service whose reports are not complete by then is
        named in a WARNING, as is one that cannot be asked at the teardown
        because its state is not known.

        A stopped command must not change the test's grades. Before they are
        given, the commands are asked only when the test has a tester, no tester
        runs, and every other service that runs is asked as well. A command that
        runs without its tool, which is not in the image, is left alone, so it
        counts as one that is not asked. Otherwise they
        are asked at the teardown (see ``test_is_over``), after the background
        monitor has been stopped, so that it does not count what the other
        services do then as failures.

        Nothing is asked of a test that Ctrl-C or an exit request ended: the
        environment, which is this manager's docker executor, says so in its
        ``test_interrupted``, read here.

        Args:
            services_managers: The test's service managers.
        """
        executor = self.docker_executor
        if getattr(executor, "test_interrupted", False) is True:
            return
        # By the note, not by the service's commands: reading those makes them
        # when the set-up failed before it did, and can fail as it did
        candidates = [
            service.service_name
            for service in services_managers
            if self.stops_on_request.get(service.service_name)
            and service.service_name not in self._asked_to_stop
        ]
        if not candidates:
            return
        if self.test_is_over:
            monitor = getattr(executor, "background_monitor", None)
            if monitor:
                monitor.stop_monitoring()

        deadline = time.monotonic() + self._wait_left
        try:
            self._ask_for_reports(services_managers, candidates, deadline)
        finally:
            self._wait_left = max(deadline - time.monotonic(), 0)

    def _ask_for_reports(
        self,
        services_managers: List[IServiceManager],
        candidates: List[str],
        deadline: float,
    ) -> None:
        """Ask the candidates that run, if it is their time, and wait.

        Args:
            services_managers: The test's service managers.
            candidates: The services whose start script knows the request and
                has not been sent it.
            deadline: When the wait ends, on the monotonic clock.
        """
        running = {
            service.service_name: self._container_runs(service.service_name, deadline)
            for service in services_managers
        }
        names = []
        for name in candidates:
            if running[name] is None:
                unknown = "docker did not say whether its container runs"
            elif running[name] and not self._entrypoint_log(name):
                unknown = (
                    "its start script has logged nothing yet, or its log "
                    "cannot be read"
                )
            else:
                if (
                    running[name]
                    and self._command_started(name)
                    # Left alone, it would see the others end before its grade
                    and (
                        self.test_is_over
                        or WITHOUT_ITS_TOOL not in self._last_attempt(name)
                    )
                ):
                    names.append(name)
                continue
            # Before the grades nothing is lost: the teardown asks again
            if self.test_is_over:
                self._warn_of_missing_reports(name, unknown)
        if not names:
            return
        if not self.test_is_over:
            others = [
                service.service_name
                for service in services_managers
                if running[service.service_name] is not False
                and (service.is_tester() or service.service_name not in names)
            ]
            if others or not any(s.is_tester() for s in services_managers):
                self.logger.info(
                    "The reports of %s are asked for once the test is graded: %s",
                    ", ".join(names),
                    (
                        f"{', '.join(others)} may still run"
                        if others
                        else "the test has no tester"
                    ),
                )
                return

        self.logger.info(
            "Asking the command of %s to stop, so that its tool writes its reports "
            "(at most %.0f s)",
            ", ".join(names),
            max(deadline - time.monotonic(), 0),
        )
        self._asked_to_stop.update(names)
        self._ran_at_the_request.update(n for n in running if running[n])
        sizes = {name: self._entrypoint_log_size(name) for name in names}
        # One command for all, so that no service sees another end long before
        # its own turn
        result = self._ask_docker(["kill", "--signal=USR1", *names], deadline)
        received = (getattr(result, "stdout", None) or "").split()
        for name in names:
            if name not in received:
                self._warn_of_missing_reports(name, "docker did not send the request")
        self._wait_for_reports(
            {name: sizes[name] for name in names if name in received}, deadline
        )

    def _wait_for_reports(self, waiting: Dict[str, int], deadline: float) -> None:
        """Wait until each start script has answered the request to stop.

        Args:
            waiting: By service, the size of its start script's log at the request.
            deadline: When the wait ends, on the monotonic clock.
        """
        asked_at = time.monotonic()
        look_at = asked_at + CONTAINER_PAUSE_SECONDS
        while waiting:
            ended = set()
            if time.monotonic() >= look_at:
                ended = {
                    name
                    for name in waiting
                    if self._container_runs(name, deadline) is False
                }
                look_at = time.monotonic() + CONTAINER_PAUSE_SECONDS
            for name, size in list(waiting.items()):
                # The log is read after the container, so a last line counts
                answer = self._entrypoint_log(name, size)
                if f"{STOP_LINE}no report" in answer:
                    self.logger.warning(
                        "The tool of %s wrote no report: it is not in the image "
                        "(%s names its program)",
                        name,
                        self._entrypoint_log_path(name).name,
                    )
                elif f"{STOP_LINE}not passed on" in answer:
                    self._warn_of_missing_reports(
                        name, "its start script could not end the command"
                    )
                elif f"{STOP_LINE}done" in answer or (
                    name in ended and ENTRYPOINT_COMPLETE in answer
                ):
                    self.logger.info(
                        "The start script of %s is done with the stop, %.1f s after "
                        "the request",
                        name,
                        time.monotonic() - asked_at,
                    )
                elif name in ended:
                    self._warn_of_missing_reports(name, "its container has ended")
                else:
                    continue
                del waiting[name]
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if waiting:
                time.sleep(min(LOG_PAUSE_SECONDS, left))
        for name in waiting:
            self._warn_of_missing_reports(
                name,
                f"they were not written within the test's {REPORT_WAIT_SECONDS} s",
            )

    def _warn_of_missing_reports(self, service_name: str, reason: str) -> None:
        """Name a service whose tool's reports may be missing or cut, and why."""
        self.logger.warning(
            "The reports of the tool of %s may be missing or cut: %s",
            service_name,
            reason,
        )

    def _ask_docker(self, docker_args: List[str], deadline: float) -> Optional[Any]:
        """Run a docker command that may take no longer than the wait has left.

        Args:
            docker_args: The command's words after ``docker``.
            deadline: When the wait ends, on the monotonic clock.

        Returns:
            The command's result, whatever its exit status, or None when no time
            is left, when the command took longer, when it could not be run or
            when there is no docker executor.
        """
        left = deadline - time.monotonic()
        if left <= 0 or not self.docker_executor:
            return None
        try:
            return self.docker_executor.execute_docker_command(
                docker_args=docker_args, timeout=left, check=False
            )
        except (OSError, subprocess.SubprocessError) as e:
            self.logger.warning(
                "docker %s gave no answer: %s", docker_args[0], type(e).__name__
            )
            return None

    def _container_runs(self, service_name: str, deadline: float) -> Optional[bool]:
        """Tell whether a service's container runs, or None when docker does not say.

        Args:
            service_name: The service, whose container has the same name.
            deadline: When the wait ends, on the monotonic clock.

        Returns:
            Whether it runs; False when there is no such container.
        """
        result = self._ask_docker(
            [
                "inspect",
                "--type",
                "container",
                "--format",
                "{{.State.Running}}",
                service_name,
            ],
            deadline,
        )
        said = (getattr(result, "stdout", None) or "").strip()
        if said in ("true", "false"):
            return said == "true"
        if "no such container" in (getattr(result, "stderr", None) or "").lower():
            return False
        return None

    def _command_started(self, service_name: str) -> bool:
        """Tell whether a start script's last attempt runs, or ran, the command.

        A start script that has logged its last line no longer answers.
        """
        attempt = self._last_attempt(service_name)
        return COMMAND_STARTS in attempt and ENTRYPOINT_COMPLETE not in attempt

    def _last_attempt(self, service_name: str) -> str:
        """Return what a start script has logged since its last attempt began."""
        log = self._entrypoint_log(service_name)
        return log[max(log.rfind(ATTEMPT_BEGINS), 0) :]

    def _entrypoint_log_path(self, service_name: str) -> Path:
        """Return where a service's start script logs, on the host."""
        folder = self.get_service_log_directory(service_name)
        return folder / f"{service_name}_entrypoint.log"

    def _entrypoint_log_size(self, service_name: str) -> int:
        """Return the size in bytes of a start script's log, 0 without one."""
        try:
            return os.lstat(self._entrypoint_log_path(service_name)).st_size
        except OSError:
            return 0

    def _entrypoint_log(self, service_name: str, start: int = 0) -> str:
        """Return what a service's start script has logged, empty when unread.

        The container can write in the folder of the log, so a link there is not
        followed and only a regular file is read.

        Args:
            service_name: The service.
            start: The byte of the log to read from.

        Returns:
            The log's text from that byte on.
        """
        path = self._entrypoint_log_path(service_name)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with open(descriptor, "rb") as log:
                if stat.S_ISREG(os.fstat(descriptor).st_mode):
                    log.seek(start)
                    return log.read().decode("utf-8", "replace")
        except OSError as e:
            self.logger.debug("Could not read %s: %s", path, e)
        return ""

    def perform_final_output_registration(
        self, services_managers: List[IServiceManager]
    ) -> None:
        """Perform final output registration with the output collection system.

        A test's outputs are collected twice: before its grades and at its
        teardown. The commands under a tool that reports once they have ended
        are first asked to stop, in one of the two (see
        :meth:`_have_reports_written`).

        Args:
            services_managers: List of service managers to register outputs for
        """
        if not self.output_collector:
            self.logger.warning("No output collector available for registration")
            return

        self.logger.info("Starting final output registration")

        self._have_reports_written(services_managers)

        # Copy container outputs to host first
        self.copy_container_outputs_to_host(services_managers)

        # Register outputs for all services using the correct interface
        try:
            # Use the output collector's registration method with correct signature
            if hasattr(self.output_collector, "register_service_outputs"):
                self.output_collector.register_service_outputs(
                    services_managers,
                    lambda service_name: self.get_service_log_directory(service_name),
                )
                self.logger.debug(f"Registered outputs for all services")
            else:
                self.logger.warning(
                    "Output collector does not have register_service_outputs method"
                )
        except Exception as e:
            self.logger.warning(f"Failed to register service outputs: {e}")

        # Log actual output files discovered
        self.log_actual_output_files()

        self.logger.info("Final output registration completed")

    def log_actual_output_files(self) -> None:
        """Log details of actual output files discovered.

        Each service's logs folder is walked by walk_entries, which does not
        descend into a link to a folder. An entry whose type or size cannot
        be read, such as a link a container leaves into a folder the host
        user cannot search, is named in a WARNING and not counted. A folder
        the walk cannot list, such as one removed during the listing, is
        named in a WARNING. The listing goes on past both, to the other
        entries and folders, so the final output registration that runs it
        does too.
        """
        self.logger.info("Discovering actual output files")

        logs_dir = self.output_dir / "logs"
        if not logs_dir.exists():
            self.logger.info("No logs directory found")
            return

        total_files = 0
        total_size = 0

        for service_dir in logs_dir.iterdir():
            if service_dir.is_dir():
                service_file_count = 0
                service_size = 0
                for entry in walk_entries(service_dir, self.logger):
                    try:
                        if not entry.is_file():
                            continue
                        entry_size = entry.stat().st_size
                    except OSError as e:
                        self.logger.warning(f"Cannot read output entry {entry}: {e}")
                        continue
                    service_file_count += 1
                    service_size += entry_size

                if service_file_count > 0:
                    self.logger.info(
                        f"Service {service_dir.name}: {service_file_count} files, "
                        f"{service_size / 1024 / 1024:.2f} MB"
                    )
                    total_files += service_file_count
                    total_size += service_size

        if total_files > 0:
            self.logger.info(
                f"Total output: {total_files} files, {total_size / 1024 / 1024:.2f} MB"
            )
        else:
            self.logger.info("No output files discovered")

    def get_service_log_directory(self, service_name: str) -> Path:
        """Get the log directory path for a specific service."""
        return self.output_dir / "logs" / service_name

    def check_disk_space(self, required_gb: float = 2.0) -> None:
        """Check available disk space before operations.

        Args:
            required_gb: Minimum required disk space in GB

        Raises:
            RuntimeError: If insufficient disk space available
        """
        try:
            # Check available space
            total, used, free = shutil.disk_usage(self.output_dir)
            free_gb = free / (1024**3)  # Convert to GB

            self.logger.debug(f"Available disk space: {free_gb:.2f} GB")

            if free_gb < required_gb:
                raise RuntimeError(
                    f"Insufficient disk space. Required: {required_gb} GB, "
                    f"Available: {free_gb:.2f} GB"
                )

            self.logger.debug(f"Disk space check passed: {free_gb:.2f} GB available")

        except Exception as e:
            self.logger.warning(f"Could not check disk space: {e}")
            # Don't fail the entire operation for disk space check issues
