"""Exceptions shared across modules."""
from __future__ import annotations


class RcloneError(RuntimeError):
    def __init__(self, message: str, network: bool = False):
        super().__init__(message)
        self.network = network  # looks like a connectivity problem (see classify_error)


class DescribeError(RuntimeError):
    pass


class StopRun(Exception):
    """Raised when the user chooses 'quit' at a --confirm prompt."""


class NetworkDown(Exception):
    """Raised when an rclone call failed AND the internet is really unreachable.
    The image being worked on is NOT saved as an error, so the next run retries it."""


class ConfigError(Exception):
    """Anything wrong with the settings / folder list - shown as a one-line error."""


class NoFolders(ConfigError):
    """Nothing says which folder to process (the runner may then ask the user)."""
