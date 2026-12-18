"""Exceptions shared across modules."""
from __future__ import annotations


class RcloneError(RuntimeError):
    def __init__(self, message: str, network: bool = False, auth: bool = False):
        super().__init__(message)
        self.network = network  # looks like a connectivity problem (see classify_error)
        self.auth = auth        # Google refused the login (expired / revoked): every further call would fail too


class DescribeError(RuntimeError):
    pass


class AuthExpired(Exception):
    """Raised when Google no longer accepts the saved login. The image in progress is NOT recorded as an error,
    so the next run (after `rclone config reconnect`) simply retries it. `rec`, when given, is a record that must
    be kept (the description was already written, only the rename is left)."""

    def __init__(self, message: str, rec=None):
        super().__init__(message)
        self.rec = rec


class StopRun(Exception):
    """Raised when the user chooses 'quit' at a --confirm prompt."""


class NetworkDown(Exception):
    """Raised when an rclone call failed AND the internet is really unreachable.
    The image being worked on is NOT saved as an error, so the next run retries it."""


class ConfigError(Exception):
    """Anything wrong with the settings / folder list - shown as a one-line error."""


class NoFolders(ConfigError):
    """Nothing says which folder to process (the runner may then ask the user)."""
