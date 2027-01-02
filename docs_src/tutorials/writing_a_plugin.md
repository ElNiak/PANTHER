# Writing a Plugin

This tutorial guides you through creating a new IUT (Implementation Under Test) plugin for PANTHER.

## Plugin Architecture

PANTHER uses a decorator-based plugin system. Every service or environment plugin:

1. Lives under `panther/plugins/services/` (for IUT/testers) or `panther/plugins/environments/`
2. Registers itself with `@register_plugin()`
3. Provides a `config_schema.py` with Pydantic models

An IUT or a tester also includes a `Dockerfile`. A protocol is registered in another way: see
[Add a Protocol Plugin](../how-to/add_protocol.md).

See the [Plugin System explanation](../explanation/plugin_system.md) for architecture details
and the [full API reference](../panther/panther/plugins/index.md) for all classes.

## Step 1: Create the Plugin Directory

With PANTHER installed from a clone in editable mode (`pip install -e .`), this command creates
`panther/plugins/services/iut/myprotocol/myimpl/` with its `__init__.py` and `myimpl.py`. An installed package writes
below `~/.panther/plugins/` instead:

```bash
panther create plugin service myimpl --protocol myprotocol
```

## Step 2: Define the Config Schema

Create `config_schema.py` with your plugin's configuration:

```python
from pydantic import Field

from panther.config.core.models.service import ServiceConfig

class MyImplConfig(ServiceConfig):
    """Configuration for MyImpl plugin."""
    build_mode: str = Field("release", description="Build mode for compilation")
    extra_flags: list[str] = Field(default_factory=list, description="Additional compiler flags")
```

## Step 3: Register the Plugin

Plugin discovery imports `myimpl.py`, the file with the name of its folder. There, the created class already has the
`@register_plugin` decorator; complete its arguments and keep the class's name, which PANTHER derives from the plugin's:

```python
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType

@register_plugin(
    name="myimpl",
    version="0.1.0",
    plugin_type=PluginType.IUT,
    supported_protocols=["myprotocol"],
    description="My custom implementation",
)
class MyimplServiceManager(
    IUTManagerEventMixin,
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IImplementationManager,
):
    ...
```

## Step 4: Add Docker Support

Create a `Dockerfile` in your plugin directory, from which PANTHER builds the service's image, and write the class's
`generate_run_command()`, which gives the command that runs in the container.

## Next Steps

- [Plugin Inventory](../plugins_inventory.md) -- See existing plugins for reference
- [Config Schema Reference](../reference/config_schema.md) -- The options of the existing plugins
