"""The MCP server add-on: one door to the ERP for every assistant.

Off unless listed in ``GOLDEN_PLUGINS``::

    GOLDEN_PLUGINS = ["golden_erp.addons.mcp_server.plugin.McpServerPlugin"]

It then serves the Model Context Protocol at ``/mcp/`` (streamable HTTP,
stateless, JSON responses). A caller signs in with the ERP credential it
already has, ``Authorization: Api-Key gk_...`` or a bearer minted from one.
Every tool call is made to the API with that same credential, so the caller's
roles, company and audit trail apply; the add-on holds no key of its own.
``tools/list`` shows a service account only the tools its roles can use.

Settings:

- ``MCP_SERVER_API_BASE_URL``: where the add-on reaches this ERP's API.
  Default: the ``GOLDEN_ERP_BASE`` environment variable the staff chat
  already uses, else ``http://127.0.0.1:8000`` (the same server). The host
  must be in ``ALLOWED_HOSTS``, and where ``SECURE_SSL_REDIRECT`` is on the
  URL must be the ``https://`` one.
- ``MCP_SERVER_MAX_CLIENTS``: how many callers' API connections are kept
  open at once (default 32).

The assistant tool library is ``golden_erp.addons.mcp_server.tools`` (it was the
top-level ``erp_assist``, which still imports until v0.6.0).

Core does not import this package; the one exception is the staff chat's
in-process tool path, inside a function, for one more release. The ``mcp``
library is the ``fincas[mcp]`` extra. Plan: docs/mcp-single-door.md.
"""
