"""Docker Image Cache - Resilient Image Management.

This module provides a caching layer for Docker image operations: an image
lookup reads a fresh cache before it asks the daemon about the one tag.

Key Features:
- TTL-based image cache, filled from its saved cache file
- Persistent cache with JSON storage, one file per target platform
- Thread-safe operations
"""

import json
import re
import stat
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Union

import docker
import requests.exceptions
from docker.errors import DockerException, NotFound

from panther.core.utils.logging_mixin import LoggerMixin

# The label every image PANTHER builds carries, with the value "true". The
# dangling-image cleanup, panther admin and a test's sweep remove only images
# that carry it.
PANTHER_BUILT_LABEL = "panther.built"
# The label that tells the containers, networks and volumes PANTHER makes from
# those it did not. The compose file gives it to each of them, set to the project
# name; docker run gives it to the localhost and Shadow environments' containers,
# set to the container's name. The end of a run, panther admin, a test's sweep and
# the busy-port network prune select by it.
PANTHER_PROJECT_LABEL = "org.panther.project"
# How long the end of a run leaves a project alone after its last container
# stopped: another run may still have to save what its containers wrote
SPARED_AFTER_STOP = timedelta(hours=1)

#: A time as Docker writes one: the seconds, any fraction, and the offset.
_DOCKER_TIME = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)"
)


def is_older_than(written: Optional[str], age: timedelta) -> bool:
    """Tell whether a time Docker gave lies more than ``age`` back.

    Python 3.10's ``fromisoformat`` reads neither a ``Z`` nor nine decimals, so
    the fraction is dropped and the ``Z`` written as an offset. The clock's
    fraction goes too: a doubt within the second counts as not older.

    Args:
        written: The time as Docker writes it, or None when it gives none.
        age: The age to compare with.

    Returns:
        True when it does. False for a time to come, for one that cannot be
        read, and for the year 1, which Docker writes when there is no time.
    """
    parts = _DOCKER_TIME.fullmatch(written) if isinstance(written, str) else None
    if parts is None:
        return False
    seconds, offset = parts.groups()
    try:
        time_given = datetime.fromisoformat(seconds + offset.replace("Z", "+00:00"))
    except ValueError:
        return False
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return time_given.year > 1 and now - time_given > age


def _short_image_id(image_id: str) -> str:
    """Return the 12 hex characters ``docker images`` shows for an image id.

    Args:
        image_id: An image id as the daemon gives it, such as
            ``sha256:<64 hex>``.

    Returns:
        The first 12 characters after the ``sha256:`` prefix.
    """
    return image_id.split(":", 1)[-1][:12]


def _short_ids_in(text: object) -> str:
    """Return ``text`` with each ``sha256:<64 hex>`` id cut to its 12 hex.

    docker-py's error text holds the request URL, and so the full id of the
    image a request named.

    Args:
        text: An error, or any object whose ``str`` is logged.

    Returns:
        The text, each full id replaced by the 12 hex ``docker images`` shows.
    """
    return re.sub(r"sha256:([0-9a-f]{12})[0-9a-f]{52}", r"\1", str(text))


@dataclass
class CachedImage:
    """Represents a cached Docker image with metadata."""

    id: str
    tags: List[str]
    size: int
    created: str
    last_seen: float

    def to_dict(self) -> Dict:
        """Convert to dictionary for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> "CachedImage":
        """Create from dictionary."""
        return cls(**data)


class DockerImageCache(LoggerMixin):
    """Thread-safe Docker image cache with TTL and fallback mechanisms.

    Provides resilient Docker image operations that can handle:
    - Docker daemon connection failures
    - Cache persistence across application restarts
    """

    def __init__(
        self,
        cache_ttl: int = 300,  # 5 minutes default TTL
        cache_file: Optional[Path] = None,
        target_platform: Optional[str] = None,
    ):
        """Initialize Docker image cache with platform-aware caching.

        Args:
            cache_ttl: Time-to-live for cached images in seconds
            cache_file: Path to persistent cache file (optional)
            target_platform: Target platform for cache isolation (e.g., 'linux/amd64')
        """
        super().__init__()
        self.__init_logger__("docker_image_cache")

        self.cache_ttl = cache_ttl
        self.target_platform = target_platform or self._detect_host_platform()

        # Generate platform-aware cache file path
        self.cache_file = self._get_platform_cache_file(cache_file)

        # Thread-safe cache storage
        self._cache: Dict[str, CachedImage] = {}
        self._cache_lock = threading.RLock()
        self._last_refresh = 0.0

        # Docker client (will be set by DockerBuilder)
        self._docker_client: Optional[docker.DockerClient] = None

        # Initialize secure cache file and directory
        self._initialize_secure_cache_file()

        # Load existing cache
        self._load_cache()

        self.logger.info(
            f"Docker image cache initialized with TTL={cache_ttl}s, "
            f"platform={self.target_platform}, cache_file={self.cache_file}"
        )

    def _detect_host_platform(self) -> str:
        """Detect the host platform for platform-aware caching.

        Returns:
            str: Platform string in Docker format (e.g., 'linux/amd64')
        """
        import platform

        # Map Python platform names to Docker platform format
        arch_map = {
            "x86_64": "amd64",
            "amd64": "amd64",
            "aarch64": "arm64",
            "arm64": "arm64",
            "armv7l": "arm/v7",
        }

        system = platform.system().lower()
        machine = platform.machine().lower()

        docker_arch = arch_map.get(machine, machine)
        return f"{system}/{docker_arch}"

    def _get_platform_cache_file(self, cache_file: Optional[Path]) -> Path:
        """Generate platform-specific cache file path.

        Args:
            cache_file: Optional cache file path override

        Returns:
            Path: Platform-specific cache file path
        """
        if cache_file:
            # If explicit cache file provided, add platform suffix
            platform_suffix = self.target_platform.replace("/", "-")
            cache_dir = cache_file.parent
            cache_name = cache_file.stem
            cache_ext = cache_file.suffix
            return cache_dir / f"{cache_name}-{platform_suffix}{cache_ext}"
        else:
            # Default platform-specific cache file
            platform_suffix = self.target_platform.replace("/", "-")
            return (
                Path.home() / ".panther" / f"docker_image_cache-{platform_suffix}.json"
            )

    def set_target_platform(self, platform: str) -> None:
        """Update target platform and reinitialize cache file if needed.

        Args:
            platform: New target platform (e.g., 'linux/arm64')
        """
        if platform != self.target_platform:
            old_platform = self.target_platform
            old_cache_file = self.cache_file

            # Save current cache before switching, while cache_file still
            # names the old platform's file
            if self._cache:
                self._save_cache()

            # Update platform and cache file path
            self.target_platform = platform
            self.cache_file = self._get_platform_cache_file(None)

            # Clear cache and reload for new platform
            with self._cache_lock:
                self._cache = {}
                self._last_refresh = 0.0

            # Initialize new platform cache
            self._initialize_secure_cache_file()
            self._load_cache()

            self.logger.info(
                f"Switched cache platform: {old_platform} -> {platform}, "
                f"cache_file: {old_cache_file} -> {self.cache_file}"
            )

    def _initialize_secure_cache_file(self) -> None:
        """Initialize cache file and directory with secure permissions.

        Creates cache directory with 700 permissions (owner read/write/execute only)
        and ensures cache file has 600 permissions (owner read/write only).
        """
        try:
            # Create cache directory with secure permissions (700 - owner only)
            self.cache_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

            # Ensure directory has correct permissions (in case it already existed)
            self.cache_file.parent.chmod(0o700)

            # If cache file exists, ensure it has secure permissions
            if self.cache_file.exists():
                self.cache_file.chmod(0o600)  # Owner read/write only
                self.logger.debug(
                    f"Secured existing cache file permissions: {self.cache_file}"
                )

            self.logger.debug(
                f"Cache directory initialized with secure permissions: {self.cache_file.parent}"
            )

        except (OSError, PermissionError) as e:
            self.logger.error(f"Failed to initialize secure cache file: {e}")
            # Don't raise exception - allow cache to work without security if necessary
            self.logger.warning("Cache will operate with default permissions")

    def _validate_cache_file_security(self) -> bool:
        """Validate cache file and directory have secure permissions.

        Returns:
            bool: True if permissions are secure, False otherwise
        """
        try:
            # Check directory permissions (should be 700)
            dir_stat = self.cache_file.parent.stat()
            dir_perms = stat.filemode(dir_stat.st_mode)[1:4]  # Owner perms (chars 1-3)

            if dir_perms != "rwx":
                self.logger.warning(
                    f"Cache directory permissions not secure: {dir_perms} "
                    f"(expected: rwx, path: {self.cache_file.parent})"
                )
                return False

            # Check file permissions if file exists (should be 600)
            if self.cache_file.exists():
                file_stat = self.cache_file.stat()
                file_perms = stat.filemode(file_stat.st_mode)[
                    1:4
                ]  # Owner perms (chars 1-3)

                if file_perms != "rw-":
                    self.logger.warning(
                        f"Cache file permissions not secure: {file_perms} "
                        f"(expected: rw-, path: {self.cache_file})"
                    )
                    return False

            self.logger.debug("Cache file security validation passed")
            return True

        except (OSError, AttributeError) as e:
            self.logger.error(f"Failed to validate cache file security: {e}")
            return False

    def set_docker_client(self, client: docker.DockerClient):
        """Set the Docker client for cache operations."""
        self._docker_client = client
        self.logger.debug("Docker client set for image cache")

    def _load_cache(self):
        """Load cache from persistent storage with security validation."""
        if not self._validate_cache_file_security():
            self.logger.warning(
                "Cache file security validation failed, proceeding anyway"
            )

        if not self.cache_file.exists():
            self.logger.debug("No cache file found, starting with empty cache")
            return

        try:
            with open(self.cache_file, "r") as f:
                data = json.load(f)

            # Validate cache file version for future compatibility
            cache_version = data.get("version")
            if cache_version != "1.0":
                self.logger.warning(
                    f"Unsupported cache version {cache_version!r} in "
                    f"{self.cache_file}, starting fresh"
                )
                with self._cache_lock:
                    self._cache = {}
                    self._last_refresh = 0.0
                return

            with self._cache_lock:
                self._cache = {
                    image_id: CachedImage.from_dict(image_data)
                    for image_id, image_data in data.get("images", {}).items()
                }
                self._last_refresh = data.get("last_refresh", 0.0)

            self._clean_expired_entries()

            self.logger.info(
                f"Loaded {len(self._cache)} cached images from {self.cache_file}"
            )

        except (json.JSONDecodeError, KeyError, TypeError) as e:
            self.logger.warning(f"Failed to load cache file: {e}, starting fresh")
            with self._cache_lock:
                self._cache = {}
                self._last_refresh = 0.0

    def _save_cache(self) -> None:
        """Save cache to persistent storage using atomic writes.

        Uses atomic write pattern (write to temp file, then rename) to prevent
        cache corruption from concurrent access or interrupted writes.
        """
        temp_file = None
        try:
            cache_data = {
                "images": {
                    image_id: image.to_dict() for image_id, image in self._cache.items()
                },
                "last_refresh": self._last_refresh,
                "saved_at": time.time(),
                "version": "1.0",  # Add version for future compatibility
            }

            # Create temporary file in same directory for atomic rename
            temp_file = self.cache_file.with_suffix(".tmp")

            # Write to temporary file with secure permissions
            with open(temp_file, "w") as f:
                json.dump(cache_data, f, indent=2)

            # Set secure permissions on temp file
            temp_file.chmod(0o600)

            # Atomic rename (replaces original file)
            temp_file.replace(self.cache_file)

            self.logger.debug(
                f"Atomically saved {len(self._cache)} images to cache file"
            )

        except (OSError, json.JSONEncodeError, PermissionError) as e:
            self.logger.error(f"Failed to save cache file: {e}")

            # Clean up temp file if it exists
            if temp_file and temp_file.exists():
                try:
                    temp_file.unlink()
                    self.logger.debug("Cleaned up temporary cache file after error")
                except OSError as cleanup_error:
                    self.logger.warning(f"Failed to cleanup temp file: {cleanup_error}")

        except Exception as e:
            self.logger.error(f"Unexpected error saving cache: {e}")

            # Clean up temp file if it exists
            if temp_file and temp_file.exists():
                try:
                    temp_file.unlink()
                except OSError:
                    pass  # Best effort cleanup

    def _clean_expired_entries(self):
        """Remove expired entries from cache."""
        current_time = time.time()
        expired_keys = []

        with self._cache_lock:
            for image_id, image in self._cache.items():
                if current_time - image.last_seen > self.cache_ttl:
                    expired_keys.append(image_id)

            for key in expired_keys:
                del self._cache[key]

        if expired_keys:
            self.logger.debug(f"Cleaned {len(expired_keys)} expired cache entries")

    def _is_cache_fresh(self) -> bool:
        """Check if cache is still within TTL."""
        return (time.time() - self._last_refresh) < self.cache_ttl

    def image_exists_in_cache(self, image_tag: str) -> Optional[bool]:
        """Check if an image exists in the current in-memory cache.

        Never asks the daemon: returns None when the cache is stale.

        Args:
            image_tag: Docker image tag to check

        Returns:
            True if found, False if not found in fresh cache,
            None if cache is stale (caller should use Docker API directly)
        """
        with self._cache_lock:
            for image in self._cache.values():
                if image_tag in image.tags:
                    self.logger.debug(f"Image '{image_tag}' found in cache")
                    return True

        # If cache is fresh and image not found, it definitively doesn't exist
        if self._is_cache_fresh():
            self.logger.debug(f"Image '{image_tag}' not found in fresh cache")
            return False

        # Cache stale — can't determine from cache alone
        self.logger.debug(
            f"Cache stale, cannot determine if image '{image_tag}' exists from cache"
        )
        return None

    def get_images_by_filter(self, **filters: Union[bool, str]) -> List[CachedImage]:
        """Get cached images matching filters.

        Supported filters:
        - dangling: bool (images with no tags)
        - tag_pattern: str (images with tags matching pattern)

        Args:
            **filters: Filter criteria

        Returns:
            List of matching cached images
        """
        results = []

        with self._cache_lock:
            for image in self._cache.values():
                # Filter by dangling status
                if "dangling" in filters:
                    is_dangling = not image.tags or image.tags == ["<none>:<none>"]
                    if filters["dangling"] != is_dangling:
                        continue

                if "tag_pattern" in filters:
                    pattern = filters["tag_pattern"]
                    if not any(pattern in tag for tag in image.tags):
                        continue

                results.append(image)

        return results

    def invalidate_cache(self):
        """Force cache invalidation."""
        with self._cache_lock:
            self._cache.clear()
            self._last_refresh = 0.0
        self.logger.info("Docker image cache invalidated")

    def remove_image(self, image_tag: str) -> bool:
        """Remove a single image entry from the cache.

        Returns True if the image was found and removed, False otherwise.
        """
        with self._cache_lock:
            removed = self._cache.pop(image_tag, None) is not None
        if removed:
            self.logger.info("Removed image '%s' from cache", image_tag)
        else:
            self.logger.debug("Image '%s' was not in cache", image_tag)
        return removed

    def get_cache_stats(self) -> Dict[str, Union[int, float, str, bool]]:
        """Get cache statistics including security status.

        Returns:
            Dictionary with cache statistics and security information
        """
        current_time = time.time()

        with self._cache_lock:
            cache_age = current_time - self._last_refresh
            total_size = sum(image.size for image in self._cache.values())
            security_valid = self._validate_cache_file_security()

            return {
                "total_images": len(self._cache),
                "cache_age_seconds": cache_age,
                "cache_fresh": self._is_cache_fresh(),
                "total_size_mb": total_size / (1024 * 1024),
                "cache_file": str(self.cache_file),
                "cache_secure": security_valid,
                "last_refresh": (
                    datetime.fromtimestamp(self._last_refresh).isoformat()
                    if self._last_refresh
                    else "never"
                ),
            }

    def image_exists(self, image_tag: str, docker_client=None) -> bool:
        """Checks if a Docker image with the given tag exists locally.

        Uses cache when fresh, falls back to fast targeted Docker API check.

        :param image_tag: Tag of the Docker image.
        :param docker_client: Docker client instance (optional, uses internal client if available).
        :return: True if exists, else False.
        """
        # Quick check: is it already in our cache?
        cached_result = self.image_exists_in_cache(image_tag)
        if cached_result is not None:
            self.logger.debug(
                f"Image '{image_tag}' cache lookup: {'found' if cached_result else 'not found'}"
            )
            return cached_result

        # Cache stale/miss — do a fast targeted Docker API check (O(1))
        client = docker_client or self._docker_client
        if client is None:
            self.logger.error(
                "Docker client is not available. Cannot check if image exists."
            )
            return False

        self.logger.debug(
            f"Cache miss for image '{image_tag}', checking with Docker API"
        )

        try:
            client.images.get(image_tag)
            self.logger.debug("Image '%s' found locally via Docker API.", image_tag)
            return True
        except NotFound:
            self.logger.debug("Image '%s' not found locally.", image_tag)
            return False
        except DockerException as e:
            self.logger.error("Error checking if image exists '%s': %s", image_tag, e)
            return False

    def remove_dangling_images(
        self, docker_client: Optional[docker.DockerClient] = None
    ) -> bool:
        """Remove the dangling images PANTHER built.

        A dangling image (``<none>:<none>``) is what a build leaves behind when
        it gives an existing image's tag to the new image. The daemon lists
        only the ids of the dangling images that carry ``panther.built=true``,
        the label every PANTHER build stamps, so a dangling image PANTHER did
        not build is never listed or removed. The image cache is not read: its
        entries carry no labels. The ids come from one listing call that
        inspects no image, so an image another process removes meanwhile
        cannot fail the listing.

        Each image is removed on its own. An image already gone when its turn
        comes counts as removed. An image the daemon refuses to remove (for
        instance one a running container uses) is logged at WARNING, and the
        rest are still removed. A daemon that stops answering (a lost
        connection or a timeout) ends the removals with one ERROR naming how
        many images were left, so a hung daemon costs one client timeout, not
        one per image. Ids are logged as the 12 hex characters ``docker
        images`` shows, also inside an error's text. The method raises none of
        Docker's or the connection's errors.

        Args:
            docker_client: The Docker client to use; when None, the client
                the cache was given.

        Returns:
            True if every listed image was removed (or none was listed);
            False if there is no client, the listing failed (nothing is then
            removed), any image could not be removed, or the daemon stopped
            answering.
        """
        # Use provided client or internal client
        client = docker_client or self._docker_client
        if client is None:
            self.logger.error(
                "Docker client is not available. Cannot remove dangling images."
            )
            return False

        try:
            image_ids = list(
                client.api.images(
                    filters={
                        "dangling": True,
                        "label": f"{PANTHER_BUILT_LABEL}=true",
                    },
                    quiet=True,
                )
            )
        except (DockerException, OSError) as api_error:
            self.logger.error("Docker API call failed: %s", api_error)
            return False

        if not image_ids:
            self.logger.debug("No dangling images found to remove.")
            return True

        removed = 0
        failed = False
        for position, image_id in enumerate(image_ids):
            short_id = _short_image_id(image_id)
            self.logger.info("Removing dangling image %s", short_id)
            try:
                client.images.remove(image_id, force=False)
            except NotFound:
                self.logger.debug("Dangling image %s is already gone", short_id)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as e:
                # The daemon, not this image, failed: every further removal
                # would wait for the same timeout.
                self.logger.error(
                    "Docker daemon stopped answering while removing dangling "
                    "image %s (%s); %s of %s dangling images left",
                    short_id,
                    _short_ids_in(e),
                    len(image_ids) - position,
                    len(image_ids),
                )
                failed = True
                break
            except (DockerException, OSError) as e:
                self.logger.warning(
                    "Could not remove dangling image %s: %s",
                    short_id,
                    _short_ids_in(e),
                )
                failed = True
                continue
            removed += 1

        self.logger.info("Successfully removed %s dangling images", removed)

        # Invalidate cache after cleanup
        self.invalidate_cache()
        return not failed
