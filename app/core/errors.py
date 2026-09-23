class SaveSyncError(Exception):
    """Base application error."""


class ConfigError(SaveSyncError):
    """Invalid configuration."""


class TransportError(SaveSyncError):
    """Transport operation failed."""
