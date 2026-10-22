class SyncMySavesError(Exception):
    """Base application error."""


class ConfigError(SyncMySavesError):
    """Invalid configuration."""


class TransportError(SyncMySavesError):
    """Transport operation failed."""
