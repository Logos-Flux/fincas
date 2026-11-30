"""Pure business logic for the ERP assist tools. Knows nothing about MCP or HTTP."""

from .callers import (
    ClientPool,
    callers_only,
    capture_result,
    current_client,
    record_result,
    require_caller_client,
    use_client,
)
from .client import (
    ERPAmbiguousError,
    ERPAuthError,
    ERPClient,
    ERPConfig,
    ERPError,
    ERPNotFoundError,
    ERPValidationError,
)

__all__ = [
    "ClientPool",
    "callers_only",
    "capture_result",
    "record_result",
    "current_client",
    "require_caller_client",
    "use_client",
    "ERPAmbiguousError",
    "ERPAuthError",
    "ERPClient",
    "ERPConfig",
    "ERPError",
    "ERPNotFoundError",
    "ERPValidationError",
]
