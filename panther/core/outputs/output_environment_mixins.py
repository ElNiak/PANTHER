"""Execution environment mixins.

This module provides standardized mixins for execution environment plugins
to ensure consistent behavior across all environments.
"""

import contextlib
import os
import re
import stat
import struct
import time
from abc import ABC
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from panther.core.outputs.output_collector import IOutputCollector
from panther.core.outputs.phase_collection_standard import PhaseCollectionStandard

# The most that is read of a capture's log: an error at the start is near its top
_CAPTURE_LOG_BYTES = 65536
# The kind of a pcapng file's first block, and those of a block with a packet
_PCAPNG_SECTION = b"\x0a\x0d\x0d\x0a"
_PCAPNG_PACKETS = (2, 3, 6)
# The most blocks that are read: tshark writes few before the first packet
_PCAPNG_BLOCKS = 5000
# The older format: how a file starts, in both byte orders, and its header's size
_PCAP_MAGIC = tuple(
    bytes.fromhex(x) for x in ("a1b2c3d4", "d4c3b2a1", "a1b23c4d", "4d3cb2a1")
)
_PCAP_HEADER_BYTES = 24


def _holds_no_packet(capture: Path) -> bool:
    """Say whether a capture is empty or holds a header and no packet.

    A file of another format than tshark's two is only looked at for its size.
    One that is gone, that the user may not read or that starts with thousands of
    blocks without a packet passes for one with packets.
    """
    try:
        # A pipe has no size: it is not opened, which would wait for a writer
        size = os.path.getsize(capture)
        if size == 0:
            return True
        with open(capture, "rb") as file:
            head = file.read(12)
            if head[:4] in _PCAP_MAGIC:
                return size <= _PCAP_HEADER_BYTES
            if head[:4] != _PCAPNG_SECTION:
                return False
            # A row of blocks, which each start with their kind and their length
            order = "<" if head[8:12] == b"\x4d\x3c\x2b\x1a" else ">"
            file.seek(0)
            for _ in range(_PCAPNG_BLOCKS):
                block = file.read(8)
                if len(block) < 8:
                    return True
                kind, length = struct.unpack(f"{order}2I", block)
                if kind in _PCAPNG_PACKETS:
                    return False
                file.seek(length - 8, os.SEEK_CUR)
    except OSError:
        pass
    return False


def _tshark_error(log: Path) -> Optional[str]:
    """Return the last error of tshark in a capture's log, None for none.

    A container wrote the log: a link is not followed, a pipe neither waited for
    nor read, and what cannot be printed is left out. tshark's line on cap_set_proc is no
    reason: it also writes that one, as root with few rights, when it records.
    """
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with open(os.open(log, os.O_RDONLY | flags), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            text = file.read(_CAPTURE_LOG_BYTES).decode(errors="replace")
    except OSError:
        return None
    # The shell's own line ends in "tshark: command not found"
    errors = [
        x
        for x in text.splitlines()
        if re.search(r"(^|\s)tshark: (?!cap_set_proc\(\) fail)", x)
    ]
    return "".join(filter(str.isprintable, errors[-1]))[:300] if errors else None


class StandardOutputCollectorMixin(IOutputCollector, ABC):
    """Standardized output collection for execution environments.

    This mixin provides a consistent way to register, collect, and manage
    outputs from execution environments. It handles container path mapping
    and provides metadata about collected outputs.
    """

    # The file that the environment records each service's packets in, by the
    # service's name and as the container names it
    _captures: Mapping[str, str] = MappingProxyType({})
    # The services whose empty packet capture a WARNING has named
    _empty_captures: FrozenSet[str] = frozenset()

    def __init__(self, *args: Any, **kwargs: Any):
        """Initialize the mixin with an empty registry of output files.

        Args:
            *args: Positional arguments passed on to the next class in the MRO.
            **kwargs: Keyword arguments passed on to the next class in the MRO.
        """
        super().__init__(*args, **kwargs)
        self.output_files = {}
        if hasattr(self, "logger"):
            self.logger.debug(
                f"StandardOutputCollectorMixin initialized for {self.__class__.__name__}, output_files created"
            )

    def register_service_outputs(self, services_managers, get_log_directory_func):
        """Register outputs with service-specific and protocol-aware patterns."""
        # Store for deferred discovery
        self.services_managers = services_managers
        self.get_log_directory_func = get_log_directory_func

        self.logger.debug(
            f"Starting register_service_outputs for {len(services_managers)} services"
        )
        self.logger.debug(f"Current output_files count: {len(self.output_files)}")

        for service_manager in services_managers:
            service_name = getattr(service_manager, "service_name", "unknown")
            log_dir = get_log_directory_func(service_name)

            # Check if log directory exists
            if not log_dir.exists():
                self.logger.warning(
                    f"Log directory not found for {service_name}: {log_dir}"
                )
                continue

            # Get service-specific output patterns if available (Option 2)
            if hasattr(service_manager, "get_output_patterns"):
                output_patterns = service_manager.get_output_patterns()
                self.logger.debug(
                    f"Using service-specific patterns for {service_name}: {output_patterns}"
                )
            else:
                # Fall back to default patterns with protocol awareness (Option 4)
                output_patterns = self._get_default_patterns_for_service(
                    service_manager
                )
                self.logger.debug(
                    f"Using default patterns for {service_name}: {output_patterns}"
                )

            # Register outputs based on patterns
            for output_type, filename_pattern in output_patterns:
                # Support {service_name} placeholder
                if "{service_name}" in filename_pattern:
                    filename = filename_pattern.format(service_name=service_name)
                    file_path = log_dir / filename

                    if file_path.exists():
                        self.register_output_file(
                            output_type, str(file_path), service_name
                        )
                        self.logger.debug(f"Registered {output_type}: {file_path}")
                elif "*" in filename_pattern:
                    # It's a glob pattern
                    self._register_pattern_outputs(
                        service_name, log_dir, output_type, filename_pattern
                    )
                else:
                    # Regular filename
                    file_path = log_dir / filename_pattern
                    if file_path.exists():
                        self.register_output_file(
                            output_type, str(file_path), service_name
                        )
                        self.logger.debug(f"Registered {output_type}: {file_path}")

            # Additional discovery if service provides custom patterns
            if hasattr(service_manager, "get_additional_output_discovery_patterns"):
                discovery_patterns = (
                    service_manager.get_additional_output_discovery_patterns()
                )
                for output_type, patterns in discovery_patterns.items():
                    for pattern in patterns:
                        self._register_pattern_outputs(
                            service_name, log_dir, output_type, pattern
                        )

        self.logger.info(
            f"Completed register_service_outputs. Total registered files: {len(self.output_files)}"
        )

    def _get_default_patterns_for_service(
        self, service_manager
    ) -> List[Tuple[str, str]]:
        """Get default output patterns for a service when it doesn't provide its own.

        This method now uses PhaseCollectionStandard for consistent pattern generation
        while maintaining backward compatibility.
        """
        # Detect service characteristics for pattern generation
        protocol = self._detect_service_protocol(service_manager)
        service_type = self._detect_service_type(service_manager)
        service_name = getattr(service_manager, "service_name", None)
        language = self._detect_service_language(service_manager)

        # Use PhaseCollectionStandard for centralized pattern generation
        patterns = PhaseCollectionStandard.get_patterns_for_service(
            protocol=protocol,
            service_type=service_type,
            service_name=service_name,
            language=language,
        )

        return patterns

    def _detect_service_protocol(self, service_manager) -> str:
        """Detect protocol from service manager."""
        if hasattr(service_manager, "service_config_to_test"):
            protocol = getattr(
                service_manager.service_config_to_test.protocol, "name", None
            )
            if protocol:
                return protocol

        # Fallback to module path detection
        module_path = service_manager.__class__.__module__
        return PhaseCollectionStandard.detect_protocol_from_path(module_path)

    def _detect_service_type(self, service_manager) -> str:
        """Detect service type (tester or iut)."""
        if hasattr(service_manager, "is_tester") and service_manager.is_tester():
            return "tester"

        # Fallback to module path detection
        module_path = service_manager.__class__.__module__
        return PhaseCollectionStandard.detect_service_type_from_path(module_path)

    def _detect_service_language(self, service_manager) -> str:
        """Detect programming language for service."""
        module_path = service_manager.__class__.__module__
        return PhaseCollectionStandard.detect_language_from_path(module_path)

    def _register_pattern_outputs(
        self, service_name: str, log_dir: Path, output_type: str, pattern: str
    ):
        """Register outputs matching a glob pattern."""
        try:
            for matching_file in log_dir.glob(pattern):
                if matching_file.is_file():
                    self.register_output_file(
                        output_type, str(matching_file), service_name
                    )
                    self.logger.debug(
                        f"Registered {output_type} from pattern: {matching_file}"
                    )
        except Exception as e:
            self.logger.error(f"Error registering pattern outputs for {pattern}: {e}")

    def register_output_file(
        self,
        output_type: str,
        file_path: str,
        service_name: str = None,
        description: Optional[str] = None,
        is_primary: bool = True,
    ) -> None:
        """Register an output file for collection.

        Args:
            output_type: Type of output (e.g., 'trace', 'profile', 'memcheck')
            file_path: Path to the output file
            service_name: Optional service name for multi-service environments
            description: Optional human-readable description of the file
            is_primary: Whether the file is a primary output rather than one
                derived from another output by post-processing
        """
        key = f"{output_type}_{service_name}" if service_name else output_type
        self.output_files[key] = {
            "path": file_path,
            "type": output_type,
            "service": service_name,
            "description": description,
            "is_primary": is_primary,
            "registered_at": time.time(),
        }

        if hasattr(self, "logger"):
            self.logger.debug(f"Registered output file: {key} -> {file_path}")
            self.logger.debug(f"Total output files now: {len(self.output_files)}")

    def collect_outputs(self) -> Dict[str, str]:
        """Collect all registered outputs with environment-aware path resolution and deferred discovery.

        Returns:
            Dictionary mapping output type to file path
        """
        outputs = {}

        self.logger.info(f"collect_outputs called for {self.__class__.__name__}")
        self.logger.debug(f"Instance ID: {id(self)}")
        self.logger.debug(
            f"Environment type: {getattr(self, 'env_sub_type', 'unknown')}"
        )

        self.logger.debug(
            "Output directory: %s", getattr(self, "output_dir", "not set")
        )
        self.logger.debug("Registered output files: %s", self.output_files)
        self.logger.info(f"Number of registered output files: {len(self.output_files)}")

        # First, try to collect from registered files
        registered_outputs = self._collect_registered_outputs()
        outputs.update(registered_outputs)

        # Then, perform deferred discovery to find additional files
        discovered_outputs = self._perform_deferred_discovery()

        # Merge discovered outputs (don't overwrite registered ones)
        for key, path in discovered_outputs.items():
            if key not in outputs:
                outputs[key] = path
                self.logger.info(f"Added discovered output: {key} -> {path}")

        self.logger.info(
            f"Total collected outputs: {len(outputs)} ({len(registered_outputs)} registered + {len(discovered_outputs) - len(set(discovered_outputs.keys()) & set(registered_outputs.keys()))} discovered)"
        )
        return outputs

    def _collect_registered_outputs(self) -> Dict[str, str]:
        """Collect outputs from registered file patterns."""
        outputs = {}
        without_a_packet = self._name_empty_captures()

        self.logger.info(
            f"Starting registered output collection with {len(self.output_files)} registered files"
        )

        for key, info in self.output_files.items():
            file_path = info["path"]
            service_name = info["service"]

            # Use environment-aware path resolution
            host_path = self._resolve_container_path_to_host(file_path, service_name)

            self.logger.debug(f"Checking registered output: {key}")
            self.logger.debug(f"  Container path: {file_path}")
            self.logger.debug(f"  Service name: {service_name}")
            self.logger.debug(f"  Resolved host path: {host_path}")
            self.logger.debug(f"  File exists: {os.path.exists(host_path)}")

            if os.path.exists(host_path):
                outputs[key] = host_path
                if Path(host_path) in without_a_packet:
                    continue
                self.logger.info(
                    f"✅ Collected registered {info['type']} output: {host_path}"
                )
            else:
                self.logger.warning(
                    f"❌ Missing registered {info['type']} output: {host_path}"
                )
                self._log_missing_file_diagnostics(host_path, file_path, service_name)

        return outputs

    def _name_empty_captures(self) -> Set[Path]:
        """Log one WARNING per service whose recorded packets are none.

        The files are those that the environment records, whether or not an output
        pattern of the service names them. One that is not there is passed over:
        nothing was started that would write it.

        Returns:
            The captures that hold no packet.
        """
        empty = set()
        for service_name, recorded in self._captures.items():
            capture = Path(self._resolve_container_path_to_host(recorded, service_name))
            # Path.exists raises for a folder that the user may not search
            if not os.path.exists(capture) or not _holds_no_packet(capture):
                continue
            empty.add(capture)
            if service_name in self._empty_captures:
                continue
            self._empty_captures |= {service_name}
            log = Path(self.output_dir) / "logs" / service_name / "packet_capture.log"
            self.logger.warning(
                "No packets of %s were recorded: %s holds none (%s)",
                service_name,
                capture,
                _tshark_error(log) or f"{log} names no error of tshark",
            )
        return empty

    def _resolve_container_path_to_host(
        self, container_path: str, service_name: str
    ) -> str:
        """Resolve container path to host path using environment-aware mapping.

        Args:
            container_path: Path inside container (e.g., "/app/logs/stdout.log")
            service_name: Name of the service

        Returns:
            Resolved host path
        """
        # If it's already a host path, return as-is
        if not container_path.startswith("/app/logs/"):
            return container_path

        if not hasattr(self, "output_dir"):
            self.logger.warning("output_dir not set, using container path as-is")
            return container_path

        # Get environment-specific path mapping
        env_type = getattr(self, "env_sub_type", "unknown")

        self.logger.debug(f"Environment type detected: {env_type}")

        if env_type == "docker_compose":
            # Docker Compose: each service has its own mounted directory
            # Volume mount: {output_dir}/logs/{service_name}:/app/logs
            # But files are actually stored in subdirectories like runtime/, artifacts/, etc.
            base_host_path = (
                container_path.replace(
                    "/app/logs/", f"{self.output_dir}/logs/{service_name}/"
                )
                if service_name
                else container_path.replace("/app/logs/", f"{self.output_dir}/logs/")
            )

            # If the direct path doesn't exist, search in subdirectories
            if not os.path.exists(base_host_path) and service_name:
                filename = os.path.basename(container_path)
                service_dir = f"{self.output_dir}/logs/{service_name}"

                # Common subdirectories where files might be stored
                subdirs = ["runtime", "artifacts", "compile", "logs", "output", "data"]

                for subdir in subdirs:
                    candidate_path = os.path.join(service_dir, subdir, filename)
                    if os.path.exists(candidate_path):
                        self.logger.debug(
                            f"Found file in subdirectory: {candidate_path}"
                        )
                        return candidate_path

                # If not found in common subdirs, do recursive search
                for root, dirs, files in os.walk(service_dir):
                    if filename in files:
                        found_path = os.path.join(root, filename)
                        self.logger.debug(
                            f"Found file via recursive search: {found_path}"
                        )
                        return found_path

            host_path = base_host_path

        elif env_type == "localhost_single_container":
            # Localhost single container: might have different mounting strategy
            # Check if service-specific directory exists, otherwise use shared
            if service_name and os.path.exists(
                f"{self.output_dir}/logs/{service_name}"
            ):
                host_path = container_path.replace(
                    "/app/logs/", f"{self.output_dir}/logs/{service_name}/"
                )
            else:
                host_path = container_path.replace(
                    "/app/logs/", f"{self.output_dir}/logs/"
                )

        elif env_type == "shadow_ns":
            # Shadow NS: files might be in simulation-specific directories
            simulation_dirs = [
                f"{self.output_dir}/shadow-results",
                f"{self.output_dir}/logs/{service_name}" if service_name else None,
                f"{self.output_dir}/logs",
            ]

            # Try to find the file in possible directories
            filename = os.path.basename(container_path)
            host_path = next(
                (
                    f"{sim_dir}/{filename}"
                    for sim_dir in simulation_dirs
                    if sim_dir and os.path.exists(f"{sim_dir}/{filename}")
                ),
                container_path.replace(
                    "/app/logs/",
                    (
                        f"{self.output_dir}/logs/{service_name}/"
                        if service_name
                        else f"{self.output_dir}/logs/"
                    ),
                ),
            )
        elif service_name:
            host_path = container_path.replace(
                "/app/logs/", f"{self.output_dir}/logs/{service_name}/"
            )
        else:
            host_path = container_path.replace("/app/logs/", f"{self.output_dir}/logs/")

        self.logger.debug(
            f"Path resolution: {container_path} -> {host_path} (env: {env_type}, service: {service_name})"
        )
        return host_path

    def _perform_deferred_discovery(self) -> Dict[str, str]:
        """Perform deferred discovery to find output files that weren't registered.

        This scans actual directories for files matching expected patterns.
        """
        discovered = {}

        if not hasattr(self, "output_dir") or not hasattr(self, "services_managers"):
            self.logger.debug(
                "Cannot perform deferred discovery: missing output_dir or services_managers"
            )
            return discovered

        self.logger.debug("Performing deferred output discovery...")

        # Scan service directories for actual files
        for service_manager in getattr(self, "services_managers", []):
            service_name = getattr(service_manager, "service_name", None)
            if not service_name:
                continue

            # Get expected log directory for this service
            # Prefer the stored get_log_directory_func (authoritative source)
            if hasattr(self, "get_log_directory_func") and self.get_log_directory_func:
                service_log_dir = str(self.get_log_directory_func(service_name))
            else:
                service_log_dir = self._get_service_log_directory_for_discovery(
                    service_name
                )

            if not os.path.exists(service_log_dir):
                self.logger.debug(
                    f"Service log directory does not exist: {service_log_dir}"
                )
                continue

            self.logger.debug(
                f"Scanning directory for {service_name}: {service_log_dir}"
            )

            # Get output patterns for this service
            patterns = []
            if hasattr(service_manager, "get_output_patterns"):
                patterns = service_manager.get_output_patterns()
            else:
                patterns = self._get_default_patterns_for_service(service_manager)

            # Scan for files matching patterns
            for output_type, pattern in patterns:
                discovered_files = self._scan_pattern_in_directory(
                    service_log_dir, pattern, service_name
                )
                for file_path in discovered_files:
                    key = (
                        f"{output_type}_{service_name}" if service_name else output_type
                    )
                    if key not in discovered:  # Don't overwrite existing
                        discovered[key] = file_path
                        self.logger.debug(f"Discovered {output_type} file: {file_path}")

        self.logger.info(
            f"Deferred discovery found {len(discovered)} additional output files"
        )
        return discovered

    def _get_service_log_directory_for_discovery(self, service_name: str) -> str:
        """Get the service log directory for discovery purposes."""
        env_type = getattr(self, "env_sub_type", "unknown")

        if env_type == "docker_compose":
            return f"{self.output_dir}/logs/{service_name}"
        elif env_type == "localhost_single_container":
            # Try service-specific first, then shared
            service_specific = f"{self.output_dir}/logs/{service_name}"
            if os.path.exists(service_specific):
                return service_specific
            return f"{self.output_dir}/logs"
        elif env_type == "shadow_ns":
            # Try multiple possible locations
            for possible_dir in [
                f"{self.output_dir}/shadow-results",
                f"{self.output_dir}/logs/{service_name}",
                f"{self.output_dir}/logs",
            ]:
                if os.path.exists(possible_dir):
                    return possible_dir
            return f"{self.output_dir}/logs/{service_name}"
        else:
            return f"{self.output_dir}/logs/{service_name}"

    def _scan_pattern_in_directory(
        self, directory: str, pattern: str, service_name: str
    ) -> List[str]:
        """Scan directory for files matching a pattern."""
        import glob

        try:
            # Handle {service_name} placeholder
            if "{service_name}" in pattern:
                pattern = pattern.format(service_name=service_name)

            # Create full path pattern
            full_pattern = os.path.join(directory, pattern)

            # Find matching files
            matching_files = glob.glob(full_pattern)

            # Filter to only existing files
            return [f for f in matching_files if os.path.isfile(f)]

        except Exception as e:
            self.logger.warning(f"Error scanning pattern {pattern} in {directory}: {e}")
            return []

    def _log_missing_file_diagnostics(
        self, host_path: str, container_path: str, service_name: str
    ):
        """Log detailed diagnostics when an output file is missing."""
        parent_dir = os.path.dirname(host_path)

        if os.path.exists(parent_dir):
            try:
                actual_files = os.listdir(parent_dir)
                self.logger.warning(
                    f"Output file not found: {host_path} (container: {container_path}, service: {service_name}). "
                    f"Directory exists but contains: {actual_files[:10]}{'...' if len(actual_files) > 10 else ''}"
                )

                # Look for similar files
                filename = os.path.basename(host_path)
                if similar_files := [
                    f
                    for f in actual_files
                    if filename.lower() in f.lower() or f.lower() in filename.lower()
                ]:
                    self.logger.info(f"Similar files found: {similar_files}")

            except OSError as e:
                self.logger.warning(
                    f"Output file not found: {host_path} (container: {container_path}, service: {service_name}). "
                    f"Directory exists but cannot list contents: {e}"
                )
        else:
            self.logger.warning(
                f"Output file not found: {host_path} (container: {container_path}, service: {service_name}). "
                f"Parent directory {parent_dir} does not exist."
            )

            # Check if parent's parent exists and what it contains
            parent_parent = os.path.dirname(parent_dir)
            if os.path.exists(parent_parent):
                with contextlib.suppress(OSError):
                    dirs_in_parent = [
                        d
                        for d in os.listdir(parent_parent)
                        if os.path.isdir(os.path.join(parent_parent, d))
                    ]
                    self.logger.info(
                        f"Available directories in {parent_parent}: {dirs_in_parent}"
                    )

    def get_output_metadata(self) -> Dict[str, Any]:
        """Get metadata about collected outputs.

        Returns:
            Dictionary with metadata for each output file, including the
            description and is_primary flag it was registered with
        """
        metadata = {}

        for key, info in self.output_files.items():
            file_path = info["path"]
            service_name = info["service"]

            # Handle container path mapping
            if file_path.startswith("/app/logs/"):
                # Map container path to host path using proper service-specific directory
                if hasattr(self, "output_dir") and service_name:
                    # Container /app/logs/ maps to {output_dir}/logs/{service_name}/
                    host_path = file_path.replace(
                        "/app/logs/", f"{self.output_dir}/logs/{service_name}/"
                    )
                elif hasattr(self, "output_dir"):
                    # Fallback to general logs directory if no service name
                    host_path = file_path.replace(
                        "/app/logs/", f"{self.output_dir}/logs/"
                    )
                else:
                    # Fallback if output_dir not set
                    host_path = file_path
            else:
                host_path = file_path

            if os.path.exists(host_path):
                stat_info = os.stat(host_path)
                metadata[key] = {
                    "size_bytes": stat_info.st_size,
                    "format": self._get_output_format(info["type"]),
                    "timestamp": time.ctime(stat_info.st_mtime),
                    "path": host_path,
                    "environment": getattr(self, "env_sub_type", "unknown"),
                    "type": info["type"],
                    "service": info["service"],
                    "description": info["description"],
                    "is_primary": info["is_primary"],
                }
            else:
                metadata[key] = {
                    "error": "File not found",
                    "path": host_path,
                    "type": info["type"],
                    "service": info["service"],
                    "description": info["description"],
                    "is_primary": info["is_primary"],
                }

        return metadata

    def _get_output_format(self, output_type: str) -> str:
        """Get the format for a given output type.

        Args:
            output_type: Type of output

        Returns:
            Format string for the output type
        """
        format_map = {
            "trace": "strace",
            "cpu_profile": "gperf_cpu_profile",
            "heap_profile": "gperf_heap_profile",
            "memcheck": "valgrind_xml",
            "helgrind": "valgrind_xml",
            "log": "text",
            "profile": "binary",
            "perf": "perf_data",
        }
        return format_map.get(output_type, "unknown")
