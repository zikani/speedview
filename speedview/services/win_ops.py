import os
from typing import Callable, Optional

from speedview.models.firewall_app import canonicalize_executable_path
from speedview.platform.windows.com_runtime import (
    AccessDeniedError,
    ElevationCancelledError,
    ServiceUnavailableError,
    WindowsProviderError,
    is_admin,
)


SpeedViewSecurityOpsError = WindowsProviderError


class InvalidExecutableError(ValueError):
    """Raised when an executable path cannot be validated as a real canonical file."""


def validate_existing_executable(
    raw_path: Optional[str],
    path_exists_fn: Optional[Callable[[str], bool]] = None,
) -> str:
    """
    Validate and return a canonical executable path that resolves to a real file.
    Raises InvalidExecutableError for empty, malformed, relative, directory, or missing paths.
    """
    canon = canonicalize_executable_path(raw_path)
    if not canon:
        raise InvalidExecutableError("Executable path could not be resolved to a valid canonical file.")
    checker = path_exists_fn or os.path.isfile
    if not checker(canon):
        raise InvalidExecutableError(f"Executable file does not exist on disk: {canon}")
    return canon


__all__ = [
    "AccessDeniedError",
    "ElevationCancelledError",
    "InvalidExecutableError",
    "ServiceUnavailableError",
    "SpeedViewSecurityOpsError",
    "WindowsProviderError",
    "is_admin",
    "validate_existing_executable",
]
