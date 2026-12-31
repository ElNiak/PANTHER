"""aioquic QUIC IUT service plugin.

Python asyncio-based QUIC implementation. The manager renders its
run command from its own templates: the example server or the
example client of aioquic's repository, run by the image's Python
interpreter. It extends `PythonQUICServiceManager`, whose
environment variables (PYTHONPATH among them) the command takes.

See `AioquicServiceManager` for the service manager and
`AioquicConfig` for configuration options.
"""
