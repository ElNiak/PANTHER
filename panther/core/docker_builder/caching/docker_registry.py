"""Docker Registry Management for PANTHER.

This module provides a registry system to track the Docker resources of PANTHER
experiments, such as the images it built.
"""

import json
import logging
import stat
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from panther.core.utils.file_utils import FileUtils
from panther.core.utils.logging_mixin import LoggerMixin


class DockerResourceType(Enum):
    """Types of Docker resources tracked."""

    IMAGE = "image"
    CONTAINER = "container"
    VOLUME = "volume"
    NETWORK = "network"
    BUILD_CACHE = "build_cache"


@dataclass
class DockerResource:
    """Represents a Docker resource tracked by PANTHER."""

    resource_id: str
    resource_type: DockerResourceType
    name: str
    created_at: str
    tags: Dict[str, str]
    metadata: Dict[str, Any]
    experiment_id: Optional[str] = None
    service_name: Optional[str] = None

    def to_dict(self) -> Dict:
        """Convert to dictionary for JSON serialization."""
        data = asdict(self)
        data["resource_type"] = self.resource_type.value
        return data

    @classmethod
    def from_dict(cls, data: Dict) -> "DockerResource":
        """Create from dictionary."""
        data["resource_type"] = DockerResourceType(data["resource_type"])
        return cls(**data)


def delete_earlier_build_record(logger: logging.Logger) -> None:
    """Delete ``~/.panther/docker_build_cache.json``, which PANTHER no longer uses.

    Earlier versions kept a record of the images they built there; it could hold
    build arguments in clear text. It is called just before a build starts. The
    file is never opened, a link goes without what it points to, and a folder of
    that name stays. A file that cannot be deleted stops no build. Each of these
    is a WARNING; a file that is not there draws no line.

    Args:
        logger: The logger of the class that starts the build.
    """
    try:
        record = Path.home() / ".panther" / "docker_build_cache.json"
    except RuntimeError:
        return  # no home folder, so no record in it

    text = (
        "the record that earlier versions of PANTHER kept of the images they built. "
        "It is no longer used, and it could hold build arguments in clear text"
    )
    try:
        mode = record.lstat().st_mode
        if stat.S_ISDIR(mode):
            logger.warning(
                "%s is a folder, not the record that earlier versions of PANTHER "
                "kept there: it is left as it is",
                record,
            )
            return
        record.unlink()
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as e:
        logger.warning("Could not delete %s, %s: %s", record, text, e)
        return

    if stat.S_ISLNK(mode):
        logger.warning(
            "Deleted the link %s to %s. What the link points to is left as it is",
            record,
            text,
        )
    else:
        logger.warning("Deleted %s, %s", record, text)


class DockerRegistry(LoggerMixin):
    """Manages Docker resource registry for PANTHER.

    Tracks Docker images, containers and volumes
    to provide better resource management and cleanup.

    The DockerRegistry class is the central, persistent store for anything Panther does with Docker. Its core responsibilities are:

    Resource Tracking
    – Keeps a JSON-backed registry of all Docker resources (images, containers, volumes, networks) that Panther creates.
    – Lets you register/unregister resources, query by type, clean up stale entries, and get high-level stats.

    CLI Integration
    – Powers the panther admin commands for:
    • Showing registry stats (_show_docker_registry)
    • Pruning stale registry entries (_prune_docker_cache)
    • Unregistering the images it removes (_remove_panther_images_all / _remove_panther_images_services)
    • Exporting/importing the entire registry (_export_docker_registry / _import_docker_registry)
    """

    def __init__(self, registry_path: Optional[Path] = None):
        """Initialize Docker registry."""
        super().__init__()

        # Set default registry path
        if registry_path is None:
            registry_path = Path.home() / ".panther" / "docker_registry.json"
        self.logger.debug(f"Using registry path: {registry_path}")
        self.registry_path = Path(registry_path)
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)

        # Load or initialize registry
        self.registry: Dict[str, Dict] = self._load_registry()

        self.logger.info(f"Docker registry initialized at: {self.registry_path}")

    def _load_registry(self) -> Dict[str, Dict]:
        """Load registry from file or create new one."""
        if self.registry_path.exists():
            try:
                data = FileUtils.read_json_file(self.registry_path)
                # Convert to DockerResource objects
                registry = {}
                for resource_id, resource_data in data.get("resources", {}).items():
                    try:
                        registry[resource_id] = DockerResource.from_dict(resource_data)
                    except Exception as e:
                        self.logger.warning(
                            f"Failed to load resource {resource_id}: {e}"
                        )
                return {"resources": registry, "metadata": data.get("metadata", {})}
            except Exception as e:
                self.logger.error(f"Failed to load registry: {e}")
                return self._create_new_registry()
        else:
            return self._create_new_registry()

    def _create_new_registry(self) -> Dict[str, Dict]:
        """Create a new empty registry."""
        return {
            "resources": {},
            "metadata": {
                "version": "1.0",
                "created_at": datetime.now().isoformat(),
                "last_updated": datetime.now().isoformat(),
            },
        }

    def _save_registry(self) -> None:
        """Save registry to file."""
        try:
            # Update last_updated timestamp
            self.registry["metadata"]["last_updated"] = datetime.now().isoformat()

            # Convert DockerResource objects to dicts
            data = {
                "resources": {
                    rid: res.to_dict()
                    for rid, res in self.registry["resources"].items()
                },
                "metadata": self.registry["metadata"],
            }

            with open(self.registry_path, "w") as f:
                json.dump(data, f, indent=2)

            self.logger.debug("Registry saved successfully")
        except Exception as e:
            self.logger.warning(f"Failed to save registry: {e}")

    def register_resource(self, resource: DockerResource) -> None:
        """Register a Docker resource."""
        self.registry["resources"][resource.resource_id] = resource
        self._save_registry()
        self.logger.info(f"Registered {resource.resource_type.value}: {resource.name}")

    def unregister_resource(self, resource_id: str) -> None:
        """Unregister a Docker resource."""
        if resource_id in self.registry["resources"]:
            resource = self.registry["resources"].pop(resource_id)
            self._save_registry()
            self.logger.info(
                f"Unregistered {resource.resource_type.value}: {resource.name}"
            )

    def get_resources_by_type(
        self, resource_type: DockerResourceType
    ) -> List[DockerResource]:
        """Get all resources of a specific type."""
        return [
            res
            for res in self.registry["resources"].values()
            if res.resource_type == resource_type
        ]

    def cleanup_stale_resources(self, max_age_days: int = 7) -> List[str]:
        """Clean up stale resources older than max_age_days."""
        cleaned = []
        current_time = datetime.now()

        for resource_id, resource in list(self.registry["resources"].items()):
            try:
                created_time = datetime.fromisoformat(resource.created_at)
                age_days = (current_time - created_time).days

                if age_days > max_age_days:
                    cleaned.append(resource_id)
                    self.unregister_resource(resource_id)
            except Exception as e:
                self.logger.warning(
                    f"Failed to check age of resource {resource_id}: {e}"
                )

        return cleaned

    def get_registry_stats(self) -> Dict[str, Any]:
        """Get statistics about the registry."""
        stats = {
            "total_resources": len(self.registry["resources"]),
            "by_type": {},
            "registry_size_kb": (
                self.registry_path.stat().st_size / 1024
                if self.registry_path.exists()
                else 0
            ),
        }

        # Count by type
        for resource_type in DockerResourceType:
            count = len(self.get_resources_by_type(resource_type))
            if count > 0:
                stats["by_type"][resource_type.value] = count

        return stats
