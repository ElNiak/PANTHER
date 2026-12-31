"""Utilities for measuring build artifacts."""

from pathlib import Path
from typing import Dict, Optional, Tuple

from panther.tools.build_paths import CLEAN_DIRS


def get_directory_size_mb(directory: Path) -> float:
    """Get the total size of a directory in megabytes.

    Args:
        directory: Path to the directory

    Returns:
        Size in megabytes
    """
    if not directory.exists() or not directory.is_dir():
        return 0.0

    total_size = 0
    for file_path in directory.rglob("*"):
        if file_path.is_file():
            try:
                total_size += file_path.stat().st_size
            except (OSError, FileNotFoundError):
                # Skip files that can't be accessed
                pass

    return total_size / (1024 * 1024)  # Convert to MB


def find_latest_wheel(
    dist_dir: Path, package_name: str
) -> Optional[Tuple[Path, float]]:
    """Find the latest wheel file and its size.

    Args:
        dist_dir: Distribution directory
        package_name: Package name to search for

    Returns:
        Tuple of (wheel_path, size_mb) or None if not found
    """
    if not dist_dir.exists():
        return None

    # Find wheel files for the package
    pattern = f"{package_name.replace('-', '_')}-*.whl"
    wheel_files = list(dist_dir.glob(pattern))

    if not wheel_files:
        # Try with the original package name
        pattern = f"{package_name}-*.whl"
        wheel_files = list(dist_dir.glob(pattern))

    if not wheel_files:
        return None

    # Get the most recently created wheel
    latest_wheel = max(wheel_files, key=lambda p: p.stat().st_mtime)
    size_mb = get_file_size_mb(latest_wheel)

    return latest_wheel, size_mb


def get_file_size_mb(file_path: Path) -> float:
    """Get the size of a file in megabytes.

    Args:
        file_path: Path to the file

    Returns:
        Size in megabytes
    """
    if not file_path.exists() or not file_path.is_file():
        return 0.0

    try:
        return file_path.stat().st_size / (1024 * 1024)
    except (OSError, FileNotFoundError):
        return 0.0


def cleanup_build_artifacts(project_root: Path) -> Dict[str, float]:
    """Clean up build artifacts and return size information.

    The directories come from ``panther.tools.build_paths.CLEAN_DIRS``, the
    single definition the build entry points share. The tracked ``docs/``
    corpus is deliberately absent from that list — it holds authored plan and
    spec files rather than generated output — while the directory the docs
    build writes to is present under its own name.

    Args:
        project_root: Root directory of the project

    Returns:
        Mapping of ``"<name>_size_mb"`` to that directory's size in megabytes,
        ``0.0`` for a directory the root does not have.
    """
    artifacts = {name: project_root / name for name in CLEAN_DIRS}

    cleanup_info = {}

    for name, path in artifacts.items():
        if path.exists():
            size_mb = get_directory_size_mb(path)
            cleanup_info[f"{name}_size_mb"] = size_mb
        else:
            cleanup_info[f"{name}_size_mb"] = 0.0

    return cleanup_info
