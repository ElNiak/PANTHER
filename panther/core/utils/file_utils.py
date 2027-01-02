"""File utilities for safe YAML/JSON/text I/O and configuration file listing."""

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

import yaml

logger = logging.getLogger(__name__)


class FileOperationError(Exception):
    """Exception raised when file operations fail."""

    pass


def spell_as_listed(name: str, names: Iterable[str]) -> str:
    """Spell a name as a list of folders or files does, whatever its letter case.

    macOS opens the folder ``quic`` as ``QUIC`` too, and Linux does not. A name that
    a user types finds the same folder on both when it is looked for in a listing.

    Args:
        name: The name as it was typed.
        names: The names that exist.

    Returns:
        ``name`` itself when it is listed, else the one listed name that differs
        from it in letter case alone. When there is no such name, or more than
        one, it is ``name`` too: a guess could take the wrong folder.
    """
    names = set(names)
    if name in names:
        return name
    alike = [one for one in names if one.lower() == name.lower()]
    return alike[0] if len(alike) == 1 else name


class FileUtils:
    """Utility class for common file operations."""

    @staticmethod
    def read_yaml_file(file_path: Union[str, Path]) -> Dict[str, Any]:
        """Read and parse a YAML file safely.

        Args:
            file_path: Path to the YAML file

        Returns:
            dict: Parsed YAML content

        Raises:
            FileOperationError: If file cannot be read or parsed
        """
        file_path = Path(file_path)

        if not file_path.exists():
            raise FileOperationError(f"YAML file not found: {file_path}")

        try:
            with open(file_path, encoding="utf-8") as f:
                content = yaml.safe_load(f)
                if content is None:
                    return {}
                return content
        except yaml.YAMLError as e:
            raise FileOperationError(f"Invalid YAML in {file_path}: {e}") from e
        except Exception as e:
            raise FileOperationError(
                f"Failed to read YAML file {file_path}: {e}"
            ) from e

    @staticmethod
    def write_yaml_file(file_path: Union[str, Path], data: Dict[str, Any]) -> None:
        """Write data to a YAML file safely.

        Args:
            file_path: Path to write the YAML file
            data: Data to write

        Raises:
            FileOperationError: If file cannot be written
        """
        file_path = Path(file_path)

        try:
            # Ensure parent directory exists
            file_path.parent.mkdir(parents=True, exist_ok=True)

            with open(file_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, default_flow_style=False, sort_keys=False)
        except Exception as e:
            raise FileOperationError(
                f"Failed to write YAML file {file_path}: {e}"
            ) from e

    @staticmethod
    def read_json_file(file_path: Union[str, Path]) -> Dict[str, Any]:
        """Read and parse a JSON file safely.

        Args:
            file_path: Path to the JSON file

        Returns:
            dict: Parsed JSON content

        Raises:
            FileOperationError: If file cannot be read or parsed
        """
        file_path = Path(file_path)

        if not file_path.exists():
            raise FileOperationError(f"JSON file not found: {file_path}")

        try:
            with open(file_path, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            raise FileOperationError(f"Invalid JSON in {file_path}: {e}") from e
        except Exception as e:
            raise FileOperationError(
                f"Failed to read JSON file {file_path}: {e}"
            ) from e

    @staticmethod
    def write_json_file(
        file_path: Union[str, Path],
        data: Dict[str, Any],
        indent: int = 2,
        default: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        """Write data to a JSON file safely.

        Args:
            file_path: Path to write the JSON file
            data: Data to write
            indent: JSON indentation level
            default: Called for each object json cannot serialise, as
                ``json.dump``'s ``default``; None raises for such objects

        Raises:
            FileOperationError: If file cannot be written
        """
        file_path = Path(file_path)

        try:
            # Ensure parent directory exists
            file_path.parent.mkdir(parents=True, exist_ok=True)

            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=indent, ensure_ascii=False, default=default)
        except Exception as e:
            raise FileOperationError(
                f"Failed to write JSON file {file_path}: {e}"
            ) from e

    @staticmethod
    def write_text_file(file_path: Union[str, Path], content: str) -> None:
        """Write text to a file safely.

        Args:
            file_path: Path to write the text file
            content: Text content to write

        Raises:
            FileOperationError: If file cannot be written
        """
        file_path = Path(file_path)

        try:
            # Ensure parent directory exists
            file_path.parent.mkdir(parents=True, exist_ok=True)

            with open(file_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as e:
            raise FileOperationError(
                f"Failed to write text file {file_path}: {e}"
            ) from e

    @staticmethod
    def find_project_root(
        start_path: Optional[Union[str, Path]] = None,
        marker: str = "pyproject.toml",
        max_depth: int = 10,
    ) -> Path:
        """Walk upward from start_path to find directory containing marker file.

        Args:
            start_path: Starting directory (defaults to cwd)
            marker: Filename to search for
            max_depth: Maximum parent directories to traverse

        Returns:
            Path to the directory containing the marker file

        Raises:
            FileOperationError: If marker cannot be found
        """
        current = Path(start_path).resolve() if start_path else Path.cwd().resolve()
        for _ in range(max_depth):
            if (current / marker).is_file():
                return current
            parent = current.parent
            if parent == current:
                break
            current = parent
        # Fallback: use cwd if it has the marker
        cwd = Path.cwd().resolve()
        if (cwd / marker).is_file():
            return cwd
        logger.warning(
            "Could not find %s; falling back to cwd %s for project root",
            marker,
            cwd,
        )
        return cwd

    @staticmethod
    def validate_path_within_root(
        path_str: Union[str, Path],
        root: Path,
        allowed_suffixes: tuple = (),
    ) -> Path:
        """Resolve path and verify it lives under root.

        Args:
            path_str: Path to validate
            root: Root directory the path must be within
            allowed_suffixes: If non-empty, path suffix must be one of these

        Returns:
            Resolved Path

        Raises:
            ValueError: If path has wrong suffix or escapes root
        """
        resolved = Path(str(path_str)).resolve()
        if allowed_suffixes and resolved.suffix.lower() not in allowed_suffixes:
            raise ValueError(
                f"Path '{path_str}' must have one of these extensions: "
                f"{', '.join(allowed_suffixes)}"
            )
        if not resolved.is_relative_to(root):
            raise ValueError(f"Path must be within the root directory ({root})")
        return resolved

    @staticmethod
    def read_text_bounded(
        file_path: Union[str, Path],
        max_bytes: int = 10 * 1024 * 1024,
    ) -> str:
        """Read text file with size limit to prevent OOM.

        Args:
            file_path: Path to the text file
            max_bytes: Maximum bytes to read (default 10 MB)

        Returns:
            File content (possibly truncated), without a leading byte-order mark

        Raises:
            FileOperationError: If file cannot be read
        """
        file_path = Path(file_path)
        if not file_path.exists():
            raise FileOperationError(f"Text file not found: {file_path}")
        try:
            if file_path.stat().st_size > max_bytes:
                with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
                    return f.read(max_bytes)
            return file_path.read_text(encoding="utf-8-sig", errors="replace")
        except Exception as e:
            raise FileOperationError(
                f"Failed to read text file {file_path}: {e}"
            ) from e


class ConfigurationLoader:
    """Utility class for listing configuration files and summarizing each one."""

    @staticmethod
    def list_configs_recursive(root: Union[str, Path]) -> List[Dict[str, Any]]:
        """Recursively list YAML configs with metadata.

        Args:
            root: Root directory to scan

        Returns:
            List[Dict[str, Any]]: One dictionary per file, with the keys name, path,
            modified, category and summary
        """
        from datetime import datetime

        root = Path(root)
        if not root.exists():
            return []
        results = []
        yaml_files = sorted(
            f for f in root.rglob("*") if f.is_file() and f.suffix in (".yaml", ".yml")
        )
        for f in yaml_files:
            category = str(f.parent.relative_to(root))
            if category == ".":
                category = ""
            summary = ConfigurationLoader.extract_config_summary(f)
            results.append(
                {
                    "name": f.name,
                    "path": str(f),
                    "modified": datetime.fromtimestamp(f.stat().st_mtime),
                    "category": category,
                    "summary": summary,
                }
            )
        return results

    @staticmethod
    def extract_config_summary(path: Union[str, Path]) -> Dict[str, Any]:
        """Extract a lightweight summary from a config YAML file.

        Args:
            path: Path to the YAML config file

        Returns:
            Dict[str, Any]: The keys test_count, test_names, services, protocols and
            environment
        """
        empty = {
            "test_count": 0,
            "test_names": [],
            "services": [],
            "protocols": [],
            "environment": "",
        }
        try:
            data = FileUtils.read_yaml_file(path)
        except FileOperationError:
            logger.warning("Failed to parse config file %s", path, exc_info=True)
            return empty
        if not isinstance(data, dict):
            return empty
        tests = data.get("tests", [])
        if not isinstance(tests, list):
            return empty

        test_names: List[str] = []
        all_services: List[str] = []
        all_protocols: set = set()
        environment = ""
        for t in tests:
            if not isinstance(t, dict):
                continue
            test_names.append(t.get("name", "unnamed"))
            net_env = t.get("network_environment", {})
            if isinstance(net_env, dict) and not environment:
                environment = net_env.get("type", "")
            services = t.get("services", {})
            if isinstance(services, dict):
                for svc_name, svc in services.items():
                    all_services.append(svc_name)
                    if isinstance(svc, dict):
                        proto = svc.get("protocol", {})
                        if isinstance(proto, dict) and proto.get("name"):
                            all_protocols.add(proto["name"])
        return {
            "test_count": len(tests),
            "test_names": test_names,
            "services": list(dict.fromkeys(all_services)),
            "protocols": sorted(all_protocols),
            "environment": environment,
        }
