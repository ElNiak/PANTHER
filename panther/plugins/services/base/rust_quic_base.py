"""Base class for Rust QUIC implementations (quiche, quinn)."""

from abc import abstractmethod
from typing import Any, Dict

from .quic_service_base import BaseQUICServiceManager


class RustQUICServiceManager(BaseQUICServiceManager):
    """Provides common functionality for Rust implementations like quiche and quinn.

    They share similar command patterns and capabilities.
    """

    def __init__(self, *args: Any, **kwargs: Any):
        """Initialize the manager and give its container the Rust runtime defaults.

        After the base initialization, each variable that
        ``_build_rust_env_vars`` returns (``RUST_LOG=info``,
        ``RUST_BACKTRACE=1``) is added to ``environments`` unless it is already
        set there, so a value from the version configuration's ``env`` or the
        service's YAML ``environment`` wins.

        Args:
            *args: Positional arguments for ``BaseQUICServiceManager``.
            **kwargs: Keyword arguments for ``BaseQUICServiceManager``.
        """
        super().__init__(*args, **kwargs)
        rust_env = self._build_rust_env_vars(self._extract_common_params())
        for name, value in rust_env.items():
            self.environments.setdefault(name, value)

    def _extract_common_params(self, **kwargs) -> Dict[str, Any]:
        """Extract Rust-specific common parameters."""
        params = super()._extract_common_params(**kwargs)

        # Rust implementations often use different log levels
        params["rust_log"] = kwargs.get("rust_log", "info")
        params["rust_backtrace"] = kwargs.get("rust_backtrace", "1")

        return params

    def _build_rust_env_vars(self, params: Dict[str, Any]) -> Dict[str, str]:
        """Build Rust-specific environment variables."""
        return {
            "RUST_LOG": params.get("rust_log", "info"),
            "RUST_BACKTRACE": params.get("rust_backtrace", "1"),
        }

    def get_supported_features(self) -> Dict[str, bool]:
        """Get common Rust QUIC features."""
        features = super().get_supported_features()
        # Most Rust implementations have good modern QUIC support
        features.update(
            {
                "memory_safety": True,
                "async": True,
                "tokio": True,
                "performance": True,
            }
        )
        return features

    @abstractmethod
    def _get_cargo_bin_name(self) -> str:
        """Get the cargo binary name for this implementation.

        This is the binary hook of a Rust manager: ``_get_binary_name``
        returns it, and ``_get_binary_path`` joins it to the working_dir when
        one is set.
        """
        pass

    def _get_binary_name(self) -> str:
        """Use cargo binary name by default."""
        return self._get_cargo_bin_name()
