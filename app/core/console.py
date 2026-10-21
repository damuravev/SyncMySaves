from __future__ import annotations

from .errors import ConfigError


def wait_on_exit(settings: dict) -> bool:
    console = settings.get("console", {})
    if not isinstance(console, dict):
        raise ConfigError("Раздел 'console' должен быть YAML-объектом.")
    enabled = console.get("wait_on_exit", True)
    if type(enabled) is not bool:
        raise ConfigError("console.wait_on_exit должен быть true или false.")
    return enabled
