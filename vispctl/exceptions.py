"""VISP exception hierarchy.

All VISP-specific errors derive from VispError, caught by visp.py main()
for structured CLI output instead of raw tracebacks.
"""

__all__ = [
    "BuildError",
    "ConfigError",
    "DeployError",
    "InstallationError",
    "MongoError",
    "NetworkError",
    "QuadletInstallError",
    "ServiceError",
    "UserError",
    "VispError",
]


class VispError(Exception):
    """Base exception for all VISP errors."""


class ConfigError(VispError):
    """Missing or invalid configuration (env files, secrets, .env flags)."""


class MongoError(VispError):
    """MongoDB connection, authentication, or query failure."""


class ServiceError(VispError):
    """Unknown, disabled, or unresolved service."""


class UserError(VispError):
    """User lookup failure or invalid user input (privilege, username)."""


class BuildError(VispError):
    """Image or Node.js project build failure."""


class DeployError(VispError):
    """Deploy update, lock, unlock, or rollback failure."""


class InstallationError(VispError):
    """Install-phase failure (netavark, networks, quadlets)."""


class QuadletInstallError(InstallationError):
    """One or more quadlet units failed validation; targets were not touched."""

    def __init__(self, message: str, errors: list[str] | None = None):
        super().__init__(message)
        self.errors = errors or []


class NetworkError(VispError):
    """Podman network ensure or configuration failure."""
