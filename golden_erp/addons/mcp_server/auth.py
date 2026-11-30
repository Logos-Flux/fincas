"""Who is calling the MCP server.

The add-on has no credentials of its own and no login of its own. It hands
the ``Authorization`` header to the API's two authenticators, the same
classes every ``/api/`` request goes through, so a key or token is accepted
here exactly when the API accepts it: revoked, expired, wrongly scoped and
unsound accounts are refused by the code that already refuses them.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from django.db import close_old_connections
from django.http import HttpRequest
from rest_framework.exceptions import AuthenticationFailed

from core.authentication import APIKeyAuthentication, BearerTokenAuthentication
from core.permissions import is_staff_principal
from core.service_accounts import is_service_account
from core.storefront import is_storefront_user

API_KEY_PREFIX = APIKeyAuthentication.API_KEY_PREFIX
BEARER_PREFIX = BearerTokenAuthentication.BEARER_PREFIX


class Refused(Exception):
    """The request must not reach the MCP server. ``status`` is 401 or 403."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Caller:
    """An authenticated caller, for the length of one request.

    ``permissions`` is every model permission a service account holds, or
    ``None`` for a staff principal (the API does not hold one to a contract).
    ``authorization`` is forwarded on each API call the caller's tools make.
    """

    username: str
    authorization: str
    permissions: frozenset[str] | None

    @property
    def holding(self) -> str:
        """A digest of what the caller may see now. A caller whose roles
        change stops sharing a client (and its lookup cache) with its old self."""
        if self.permissions is None:
            return "staff"
        return hashlib.sha256("\n".join(sorted(self.permissions)).encode()).hexdigest()

    def __repr__(self) -> str:  # never print the credential
        return f"Caller({self.username!r})"


def authenticate(authorization: str, path: str, remote_addr: str = "") -> Caller:
    """Resolve an ``Authorization`` header value, or raise :class:`Refused`.

    Runs database queries: call it through ``sync_to_async``.
    """
    close_old_connections()
    try:
        return _authenticate(authorization, path, remote_addr)
    finally:
        close_old_connections()


def _authenticate(authorization: str, path: str, remote_addr: str) -> Caller:
    if authorization.startswith(API_KEY_PREFIX):
        authenticator = APIKeyAuthentication()
    elif authorization.startswith(BEARER_PREFIX):
        authenticator = BearerTokenAuthentication()
    else:
        raise Refused(401, "Send your ERP credential: Authorization: Api-Key <key> or Bearer <token>.")

    # Only the Authorization header is passed on. The legacy X-API-Key header
    # is not accepted here: it is not what gets forwarded to the API.
    request = HttpRequest()
    request.method = "POST"
    request.path = request.path_info = path
    request.META = {"HTTP_AUTHORIZATION": authorization, "REMOTE_ADDR": remote_addr}
    try:
        resolved = authenticator.authenticate(request)
    except AuthenticationFailed as exc:
        raise Refused(401, str(exc.detail)) from exc
    if resolved is None:
        raise Refused(401, "Invalid credential.")
    user = resolved[0]

    if is_storefront_user(user):
        # Storefront tokens are issued to the public. They are for the shop.
        raise Refused(403, "The storefront identity cannot use the MCP server.")
    if is_service_account(user):
        if not user.is_active or user.is_staff or user.is_superuser:
            # The API refuses such an account every request; do not list tools for it.
            raise Refused(403, "This service account is not usable.")
        return Caller(user.username, authorization, frozenset(user.get_all_permissions()))
    if is_staff_principal(user):
        return Caller(user.username, authorization, None)
    raise Refused(403, "A staff or service account is required.")
