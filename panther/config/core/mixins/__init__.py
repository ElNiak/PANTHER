"""Configuration manager mixins for modular functionality.

This package implements a mixin-based architecture that decomposes the
``ConfigurationManager`` into independently testable units, each owning a
single configuration concern. The canonical composition order used by
``panther.config.core.manager.ConfigurationManager`` is::

    class ConfigurationManager(
        ConfigLoadingMixin,          # 1. Core file/dict loading
        ValidationOperationsMixin,   # 2. Multi-stage validation pipeline
        ErrorHandlerMixin,           # 3. Error handling (from panther.core)
    ):
        ...

MRO (Method Resolution Order) notes
    All mixins inherit from ``LoggerMixin`` (via ``panther.core.utils``), so
    Python's C3 linearisation resolves ``super().__init__()`` chains
    correctly as long as every mixin calls ``super().__init__()``.

    The ordering above is significant:

    * ``ValidationOperationsMixin`` comes after the loading mixin so that
      validation operates on fully loaded configs.
    * ``ErrorHandlerMixin`` is last because it provides a catch-all error
      boundary used by all other mixins.

Mixin responsibilities
    ``ConfigLoadingMixin``
        Loading from YAML files and dictionaries, with early port-conflict
        checks. ``load_full_config`` splits one YAML file into the global and
        experiment configs, and ``load_global_config`` builds only the global
        one; ``GlobalConfigBuilder`` applies the ``PANTHER_*`` environment
        variables to the global part.

    ``ValidationOperationsMixin``
        Schema validation via Pydantic, business-rule validation, auto-fix
        suggestions, and validation result reporting.
"""

from .config_loading import ConfigLoadingMixin
from .validation_ops import ValidationOperationsMixin

__all__ = [
    "ConfigLoadingMixin",
    "ValidationOperationsMixin",
]
