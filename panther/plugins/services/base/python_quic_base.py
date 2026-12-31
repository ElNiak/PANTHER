"""Base class for Python QUIC implementations (aioquic)."""

from abc import abstractmethod
from typing import Any, Dict

from .quic_service_base import BaseQUICServiceManager


class PythonQUICServiceManager(BaseQUICServiceManager):
    """Provides common functionality for Python implementations like aioquic.

    They use Python modules and async patterns.
    """

    def _extract_common_params(self, **kwargs) -> Dict[str, Any]:
        """Extract Python-specific common parameters."""
        params = super()._extract_common_params(**kwargs)

        # Python-specific settings
        params["python_path"] = kwargs.get("python_path", "/opt/aioquic")
        params["asyncio_debug"] = kwargs.get("asyncio_debug", False)

        return params

    def _build_python_env_vars(self, params: Dict[str, Any]) -> Dict[str, str]:
        """Build Python-specific environment variables."""
        env_vars = {
            "PYTHONPATH": params.get("python_path", "/opt/aioquic"),
            "PYTHONUNBUFFERED": "1",
        }

        if params.get("asyncio_debug"):
            env_vars["PYTHONASYNCIODEBUG"] = "1"

        return env_vars

    def get_supported_features(self) -> Dict[str, bool]:
        """Get common Python QUIC features."""
        features = super().get_supported_features()
        # Python implementations have good async support
        features.update(
            {
                "async": True,
                "asyncio": True,
                "python": True,
                "interpreted": True,
            }
        )
        return features

    @abstractmethod
    def _get_python_module(self) -> str:
        """Get the Python module to execute.

        This is the binary hook of a Python manager: ``_get_binary_name``
        turns it into ``python -m <module>`` unless the manager overrides
        ``_get_binary_name`` itself, as aioquic does. That is a command line,
        not a path: ``_get_binary_path`` joins it to a working_dir as it would
        a path, which then names no file, and without a working_dir
        ServiceManagerMixin's placeholder gets a whole command line where it
        expects one binary. So a Python manager renders its own run command.
        """
        pass

    def _get_binary_name(self) -> str:
        """Use python -m module syntax by default."""
        return f"python -m {self._get_python_module()}"
