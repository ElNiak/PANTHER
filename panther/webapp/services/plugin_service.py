"""PluginService -- plugin discovery and metadata browsing for the web UI.

This module wraps PANTHER's PluginManager (the central registry that
discovers, validates, and catalogues all installed plugins) to provide
a simple, web-friendly API for listing plugins and inspecting their
metadata.

PANTHER's plugin system uses decorator-based registration
(``@register_plugin()``, ``@register_protocol()``) and an
inheritance-based template-method pattern.  Each plugin registered by
``@register_plugin()`` ships a ``PluginManifest`` that describes its name,
version, supported protocols, capabilities, license, config schema, and
more.  Discovery scans the
plugin folders the ``PluginManager`` singleton held when it last scanned,
imports their plugin modules, and collects every manifest that
``@register_plugin()`` has deposited in the process, including those of
plugin modules that other code imported from elsewhere.  Protocol plugins,
registered by ``@register_protocol()``, are imported but deposit no
manifest, so they are not listed.  By default those folders are
``protocols``, ``services/iut``, ``services/testers``,
``environments/network_environment`` and
``environments/execution_environment`` under ``panther/plugins/``.
``panther web`` lists plugins before it opens its address, so the web UI
builds the manager with that default list.  When that failed, or when an
application calls ``create_app`` itself, the first page or topology API
request that lists plugins before the first run does it (the dashboard at
``/`` lists them), and every open page waits meanwhile.  The first run's
configuration manager later passes its own list,
which on an installed PANTHER adds the folders under
``~/.panther/plugins/``, whether or not they exist yet; the manager adopts
that list, checks it at once, and scans the folders when they hold a plugin
main file (``<name>/<name>.py``) that the last scan did not record.  So a
web run finds a plugin under ``~/.panther/plugins/`` that its services or
environments name, whatever was listed before it, while the dashboard and
plugins pages list such a plugin only once a run has been started.

The manager scans its folders again when it is asked for plugins and its
list is out of date: a plugin's main file is new or modified since the
last scan, or that scan is older than the manager's ``cache_ttl``, an hour
by default.  A run that builds a service or an environment from a listed
plugin whose file is gone forces a scan too.  A scan brings in only plugin
modules the process has not imported yet.  So a
plugin added while the server runs is found without a restart, but these
need one: an edited plugin, which keeps its first code and metadata, a
removed plugin, which stays listed, and a plugin whose first import
failed, which is not imported again.  Each scan reads every plugin's
version configuration files again, but an edit to one starts no scan.

Caching strategy:
    ``PluginService`` caches the discovery result after the first
    successful call to ``list_plugins()``.  If discovery fails (e.g.
    because a plugin has an import error), the failure is **not** cached
    so that a subsequent call can retry.  The cache lives as long as the
    instance, and nothing invalidates it.  The dashboard and plugins
    pages build one instance per render, so a newly added plugin shows on
    the next render; the topology service shares one instance for the
    whole process, which keeps the first plugins it discovers until the
    server restarts.  The configuration editor does not use this service:
    it runs one discovery of its own per process, which ``panther web``
    starts once this service's list is loaded, before it opens its address.
    It then reads the process's plugin registry, so it offers a newly added
    plugin only once the manager has scanned again, for one of those pages
    or for a run.
"""

import logging
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from panther.plugins.core.structures.plugin_manifest import PluginManifest
    from panther.plugins.core.structures.plugin_metadata import PluginMetadata

logger = logging.getLogger(__name__)


class PluginService:
    """Web-friendly facade over PluginManager (PANTHER's central plugin registry).

    PluginService delegates to ``PluginManager.discover_plugins()`` to scan
    the plugin folders (the module docstring names them), import plugin
    modules, and collect ``PluginMetadata`` dataclass instances for the
    plugins that ``@register_plugin()`` decorators have registered in the
    process.

    The class uses a simple *cache-on-first-success* strategy: after a
    successful discovery run, results are stored in ``_plugins_cache`` and
    returned on all subsequent calls.  If discovery fails (e.g. due to an
    import error in a plugin module), the failure is **not** cached, allowing
    the next call to retry.

    All returned objects are ``PluginMetadata`` dataclass instances from
    ``panther.plugins.core.structures.plugin_metadata`` with fields:
    ``name``, ``type``, ``version``, ``description``,
    ``supported_protocols``, ``capabilities``, ``tags``, ``status``,
    ``path``; and a ``.to_dict()`` method for JSON serialisation.

    Attributes:
        _plugins_cache: Cached list of ``PluginMetadata``, or ``None`` if
            discovery has not yet succeeded.

    Example::

        svc = PluginService()
        for plugin in svc.list_plugins():
            print(plugin.name, plugin.version, plugin.supported_protocols)
    """

    def __init__(self):  # noqa: D107
        self._plugins_cache = None

    def list_plugins(self) -> list["PluginMetadata"]:
        """Discover and return all registered plugins as ``PluginMetadata`` instances.

        While nothing is cached (the first call, or every call after a
        discovery that raised), asks ``PluginManager``, which serves its own
        cache while it is valid (``enable_cache``, a TTL and a check for new
        or modified plugin main files).  Once that cache is invalid, the
        manager scans its plugin folders again, so a plugin added to them
        since is listed.  A scan does not run an already imported module
        again: an edited plugin keeps its first metadata and a removed one
        stays listed until the process restarts.
        Subsequent calls return the cached result; a discovery that succeeds
        with no plugins is cached as an empty list.  If discovery raises an
        exception, an empty list is returned and the failure is logged as a
        warning; the next call will retry discovery.

        Returns:
            A list of ``PluginMetadata`` instances representing all
            discovered plugins.  Returns an empty list on failure.
        """
        if self._plugins_cache is not None:
            logger.debug("Returning %d cached plugins", len(self._plugins_cache))
            return self._plugins_cache

        try:
            from panther.plugins.plugin_manager import PluginManager

            # An initialized manager is reused as it is; PluginManager() with
            # no arguments would change none of its settings either.
            # While another thread is still building the manager it is not
            # yet marked initialized, and the call below takes the build lock
            # in turn. If that thread's build already holds the lock, the
            # call waits for it and changes nothing; if that build fails, the
            # call builds the manager itself with the defaults. If the call
            # takes the lock first, it builds the manager itself with the
            # default folders and cache settings; the other thread's call then
            # updates it, so that thread's folder list and the cache settings
            # it names win, and its folder list is checked at once.
            existing = getattr(PluginManager, "_instance", None)
            if getattr(PluginManager, "_initialized", False) and existing is not None:
                pm = existing
            else:
                pm = PluginManager()
            discovered = pm.discover_plugins()
            self._plugins_cache = list(discovered.values())
            logger.info(
                "Plugin discovery complete: %d plugins found", len(self._plugins_cache)
            )
        except Exception as e:
            logger.warning("Failed to discover plugins: %s", e)
            return []  # Don't cache failure — allow retry on next call

        return self._plugins_cache

    def get_plugin_detail(self, name: str) -> Optional["PluginMetadata"]:
        """Look up a single plugin by name and return its ``PluginMetadata``.

        Matches by name alone, whatever the plugin's type.  Discovery keys
        plugins by name, so no two listed plugins share a name.

        Args:
            name: The plugin name to search for (exact, case-sensitive
                match against ``PluginMetadata.name``).

        Returns:
            The matching ``PluginMetadata`` instance, or ``None`` if no
            plugin with that name is found.
        """
        for p in self.list_plugins():
            if p.name == name:
                return p
        logger.debug("Plugin not found: %s", name)
        return None

    def get_plugin_manifest(self, name: str) -> Optional["PluginManifest"]:
        """Retrieve the full ``PluginManifest`` for a plugin by name.

        Unlike ``get_plugin_detail`` (which returns the lightweight
        ``PluginMetadata`` dataclass), this method returns the original
        ``PluginManifest`` stored in the decorator registry
        (``get_decorated_plugins``).  The manifest includes all fields
        that are lost during catalog re-creation, such as ``license``,
        ``homepage``, ``config_schema``, and ``config_model``.

        This method triggers a full plugin discovery to ensure that all
        decorator registrations have been executed.

        Args:
            name: The plugin name to search for (exact, case-sensitive
                match against ``PluginManifest.name``).

        Returns:
            The matching ``PluginManifest`` instance, or ``None`` if the
            plugin is not found or discovery fails.
        """
        try:
            # Ensure discovery has run (uses cached result if available)
            self.list_plugins()

            from panther.plugins.core.plugin_decorators import get_decorated_plugins

            for _plugin_id, (_cls, manifest) in get_decorated_plugins().items():
                if manifest.name == name:
                    return manifest
        except Exception as e:
            logger.warning("Failed to get plugin manifest for %s: %s", name, e)
        return None
