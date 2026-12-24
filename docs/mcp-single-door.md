# One MCP door for every assistant

Status: steps 1 to 5 are in v0.4.8 and v0.5.0; step 6 is open.

## The goal

Access to ERP data for assistants is defined in one place.

Every assistant that reads or changes ERP data connects to one MCP server as a client: the staff
chat at `/erp/chat/`, an external assistant holding a service key, a coding agent. Which tools and
which data a caller gets is decided by that caller's ERP roles and nowhere else.

A second requirement: the MCP server is an add-on module, not part of the core release. It
lives in this repository as an app, but core must not depend on it: with the add-on off, and with
the `mcp` package not installed, every core app starts, serves and passes its tests. Nothing in
core imports the add-on.

## Where access is decided today

| Caller | How it reaches the tools | What limits it |
| :--- | :--- | :--- |
| Staff chat | imports every `@mcp.tool` function in-process (`chat/llm/tool_schema.py`, `chat/tools.py`) | nothing per user. Every tool, for every signed-in staff member, through the one key in `GOLDEN_ERP_API_KEY` |
| An external assistant | a deployment's own HTTP wrapper around `erp_assist.mcp_adapter` | a bearer token for the wrapper, a tool allowlist file on that host, and the ERP role of the service key the wrapper holds |
| A coding agent | `python -m erp_assist.mcp_adapter` over stdio | whatever key is in its environment |

So one question ("may this caller change a purchase order?") has up to four answers kept in four
places: an env key, a role in `GOLDEN_ROLES`, an allowlist file, and a wrapper token.

Two facts about the current code that the plan leans on:

- Every tool goes through one function, `mcp_adapter._run`, which gets its HTTP client from
  `_get_client()`. That client is one process-wide object built from the environment.
- The ERP already enforces what a service account may do on every API request
  (`core/service_accounts.py`, `service_contract_allows`). A tool is only a caller of that API.

## Design

1. **The server is an add-on of the ERP, mounted at `/mcp/`** on the same ASGI app when the
   add-on is enabled (streamable HTTP, stateless). It is written in
   `golden_erp/addons/mcp_server` from the first line, not built in core and moved later. No second service to deploy, and no second credential: a caller authenticates with
   the ERP credential it already has (`Authorization: Api-Key gk_…`, or a bearer minted from one).
   A separate process stays possible for anyone who wants it (`python -m erp_assist.server`), with
   the same pass-through auth. The stdio adapter stays for local use.
2. **A tool call acts as its caller.** The server puts the caller's credential on the HTTP client
   used for that call. The API then applies that caller's role, company and audit trail. The
   server holds no ERP key of its own.
3. **`tools/list` shows a caller only the tools its roles can use.** Each tool declares the model
   permissions it needs (`orders.view_order`, `purchasing.add_purchaseorder`). A caller whose
   roles lack them does not see the tool. This is a convenience for the model, not the gate: the
   gate is the API, which refuses the call anyway.
4. **The staff chat is an MCP client.** It lists and calls tools through the server instead of
   importing them. The in-process import and `chat/tools.py` dispatch go away.
5. **Then the rest of the move:** the tool library (`erp_assist`) joins the server under
   `golden_erp.addons.mcp_server` (a deprecated import alias for one minor release), and `mcp`
   moves to an extra. This is only possible once the chat no longer imports the tools.

What retires once this is live: per-host allowlist files, wrapper tokens, and the shared key the
chat uses.

### How step 3 is built

- **One generic hook in core, nothing MCP-specific.** `BasePlugin.get_asgi_mounts()` lets a
  plugin serve a path prefix with its own ASGI app. `config/asgi.py` asks the plugin registry
  for mounts once at startup. With no mounts it returns Django's own ASGI application object,
  not a wrapper, so a deployment without the add-on runs exactly the code it runs today. With
  mounts, a small dispatcher sends a request whose path starts with a mounted prefix to that
  app and everything else to Django, and runs each mount's startup and shutdown.
- **The add-on is a plugin**, `golden_erp.addons.mcp_server.plugin.McpServerPlugin`, enabled by
  listing it in `GOLDEN_PLUGINS`. It mounts the MCP library's streamable HTTP app (stateless,
  JSON responses) at `/mcp/`. The library speaks both the handshake protocol and the
  single-exchange one (2026-07-28); the add-on does not reimplement either.
- **Authentication happens before the MCP library sees the request.** An ASGI wrapper resolves
  the `Authorization` header with the ERP's own resolvers (`resolve_api_key`, the bearer
  resolver). No credential or a bad one is a 401 from the wrapper. The add-on mints nothing and
  stores nothing.
- **Per caller, inside the MCP library's middleware:** `tools/list` is cut down to
  `tools_visible_to(...)` for a service account and left whole for a staff principal;
  `tools/call` for a tool the caller cannot see is answered as an unknown tool; an allowed
  call runs inside `use_client(...)` with a client leased for that caller's credential.
- **Tool calls go to the API over HTTP on the same host** (`MCP_SERVER_API_BASE_URL`, default
  the local port), carrying the caller's credential, so company scope and the audit trail apply
  as for any API caller.
- **A tool call never borrows the server's own key.** The web process holds a full-access key
  in its environment for the staff chat. Inside a request to `/mcp/`, a tool call that has no
  caller's client fails (`require_caller_client`) instead of falling back to that key.

### How step 4 is built

- **A switch, off by default.** `CHAT_TOOLS_VIA_MCP` chooses where the chat gets its tools. Off:
  the tool library is called in-process with `GOLDEN_ERP_API_KEY`, as before. On: the chat lists
  and calls tools over MCP (`chat/mcp_client.py`), signed in with `CHAT_MCP_API_KEY`. Turned on
  without a key, the project fails its system check (`chat.E001`).
- **The client is a few lines of `httpx`**, not the `mcp` library: one JSON exchange per request
  to `CHAT_MCP_URL` (default `http://127.0.0.1:8000/mcp/`). The chat therefore works where the
  `mcp` package is not installed, and any MCP server can stand behind the URL.
- **The `staff-chat` role.** `golden_erp.addons.mcp_server.roles.staff_chat_role()` returns a
  service role holding every permission a tool needs. Add it to `GOLDEN_ROLES`, then:

  ```
  manage.py create_api_key --name staff-chat --role staff-chat --company <company>
  ```

  and put the printed key in `CHAT_MCP_API_KEY`. `staff_chat_role(without=(...))` leaves
  permissions out; every tool that needs one of them disappears from the chat. A role is made of
  permissions, so two tools that need the same permission come and go together.
- **What the model sees does not change.** A test compares each tool's name, description and
  input schema over MCP with the in-process one, and a record and a list of none, one and two
  rows with what the same tool returns in-process.
- **The server sends a tool's return value itself**, in `structuredContent.result`, next to the
  text blocks it always sent. MCP's text form sends a list as one block per item, so a one-row
  list reads as a single record and an empty list as nothing. Other clients are unaffected: the
  text blocks are unchanged.
- **The tool list is reused for 60 seconds**, so a role change reaches the chat within a minute.
- **If the server is down or refuses the key**, the turn goes on without tools and a tool call
  returns an error the model can read. The chat never falls back to the in-process path or to
  `GOLDEN_ERP_API_KEY` while the switch is on.
- **Who asked.** Every tool call that is not a read (`list_`, `get_`, `find_`) writes a
  `core.AuditLog` row: action `chat_tool_call`, the signed-in person, the chat session, the tool
  and its arguments, and whether it failed. The row is written as soon as the call returns,
  before the result is sent to the browser, so a closed tab does not lose it. This is written by
  the chat for both paths. It is the chat's statement of who asked; the API does not take a
  person's name from a service account. Tools that only read but are not named `list_`, `get_`
  or `find_` (`my_day`, the CRM reports, `draft_follow_up`) are recorded too.

### How step 5 is built

- **The tool library is `golden_erp.addons.mcp_server.tools`.** Same modules, same tools; only
  the path changed. `erp_assist` is kept as an import alias until v0.7.0: it warns once and hands
  out the same module objects, so no tool is registered twice. Run the stdio adapter as
  `python -m golden_erp.addons.mcp_server.tools.mcp_adapter`; `python -m` does not work through
  the alias.
- **`mcp` is the extra `fincas[mcp]`**, no longer a dependency of the core package
  (`requirements/mcp.txt`; the container image and the test environment install it).
- **Core without it.** A test starts the project in a process where `mcp` cannot be imported:
  settings, every URL module, the ASGI entry point and the chat load, nothing from the add-on is
  loaded, and the chat answers with no tools. The project then warns at start-up (`chat.W001`).
- **Two imports of the add-on remain outside it**, both inside a function in the chat's
  in-process path (`chat/tools.py`, `chat/llm/tool_schema.py`). A test names them and fails for
  any other. They are removed with the in-process path, one release after step 4 ships.

Upgrading a deployment whose chat still uses the in-process path: install `fincas[mcp]`, or the
chat loses its ERP tools.

Turning step 4 on for a deployment: enable the add-on in `GOLDEN_PLUGINS`, add the role, create the
key, set `CHAT_MCP_API_KEY` and `CHAT_TOOLS_VIA_MCP=1`. Turning it off again is the one switch.

## Decisions

| # | Question | Decision |
| :--- | :--- | :--- |
| 1 | Where does the server run, and how do callers authenticate? | Inside the ERP at `/mcp/`, with the caller's own ERP credential. |
| 2 | Two copies of the tool library exist and have diverged. Which one? | `erp_assist` in this repository. A deployment's older vendored copy is archived. |
| 3 | When do the in-process import and the separate allowlists retire? | In the release that ships step 4, after one release where both paths exist behind a setting. |
| 4 | Does the staff chat act as the signed-in person or as one service identity? | **A now: one service identity, with the person recorded. B later, see below.** |
| 5 | Core or add-on? | Add-on. In the repository, off by default, never imported by core. |

### Who the staff chat acts as

Today the rule in `core/service_accounts.py` is that a machine credential never acts as a person
(`resolve_token_subject`: "Never a human"). The chat needs a credential to call the API with.

- **A. One service identity for the chat, with the person recorded.** A `staff-chat` service role
  in `GOLDEN_ROLES` says what the chat can do; the signed-in user is written to the audit trail
  of each change. No new kind of credential. Every staff member gets the same tools in chat,
  whatever their own permissions are. That is narrower than today (today the chat has every tool).
- **B. The chat acts as the signed-in person.** A short-lived token for that user, valid only for
  the MCP path, so the chat can do exactly what the person can do in the back office. This needs
  a new token subject and relaxes the "never a human" rule for one narrow case; it is an auth
  change and gets its own review.

Decided: **A ships first.** B follows without undoing A: the client code is the same, only the
credential the chat presents changes.

What A costs: nothing the chat can do today. Five tools were closed to every service account
and have been opened, each to a role that holds the permission named here:

- `create_product`, `update_product`, `set_product_visibility`: catalog writes were staff-only.
  A service account now writes the catalog when its role holds `products.add_product` /
  `products.change_product` (and deletes with `products.delete_product`), inside its own
  company. With `products.view_product` it reads the whole catalog of its company, so it can
  read back a hidden product it wrote. The storefront identity still never writes.
- `move_stage`: the engagement `move` action is in the contract as `crm.change_engagement`.
- `win_engagement`, `lose_engagement`: need `crm.close_engagement`, a permission that exists
  only for closing a deal, so a role that may move stages does not also decide outcomes.
  Both preview without `confirm=True`, refuse a deal that is already closed, and `lose`
  takes a `GOLDEN_LOSS_REASONS` key (`unknown` refused; an unknown key comes back with the
  valid ones). `reopen` stays closed: it needs a signed-in person.
- `list_tasks`, `complete_task`, `cancel_task`, `reschedule_task`: a task's `complete`,
  `cancel` and `reopen` actions are in the contract as `crm.change_task` (they are edits of
  the task; no custom permission). The three writers preview without `confirm=True`. There
  is no reopen tool, though a key holding `crm.change_task` may call the action.
- `log_communication`: `POST communications/` with `communications.add_communication`,
  which a role already needed to log by hand. It records a call, meeting, note or a message
  a person sent themselves (provider `manual`, editable) and sends nothing. It previews
  without `confirm=True`, because an entry cannot be deleted and moves the deal's
  last-activity time for good, and it refuses a future or offset-less `occurred_at`.
  `staff_chat_role()` gains `crm.change_task` and `communications.add_communication`;
  pass them in `without` to withhold them.
- `receive_purchase_order`: needs `purchasing.receive_purchaseorder`, a permission that
  exists only for receiving, because it moves stock and posts to the ledger. It goes
  through `purchasing.services.receive_purchase_order`, the service behind the PO page's
  "Receive": quantities over what is still to come, a foreign line, a closed PO or a closed
  period are refused before anything is written. The tool derives an idempotency key from
  the PO, the lines (quantities to the thousandth), the note and the tracking number, so a
  call retried after a timeout finds its receipt instead of receiving twice, and says
  `already_recorded` instead of reporting a second receipt. Without `confirm=True` it
  reads the PO and returns a preview. A key may not receive against a PO still in draft
  or waiting for approval. `create_receipt` remains a bare header
  (no lines, no stock) and now says so. `staff_chat_role()` includes the new permissions;
  pass them in `without` to keep the chat from receiving stock or closing deals.
- `send_order_confirmation`: needs `orders.send_order_confirmation`, a permission that exists
  only for this. Holding `change_order` does not send mail. The action sends one email per
  order, to the customer on the order: the sent mark cannot be cleared through the API, the
  customer must belong to the same company, and a service account is refused for an order
  that is incomplete, canceled, declined or disputed.
- `record_invoice_payment`, `refund_payment`: each needs a permission that exists only for
  it, `payments.record_payment` and `payments.refund_payment`, because both post to the
  ledger. Holding `add_payment` or `change_salesinvoice` does not book money. Both go
  through the services the invoice page uses, take an idempotency key, and need
  `confirm=True` from the model. `staff_chat_role()` includes the two permissions; pass
  them in `without` to keep the chat from booking money.
- `send_invoice_email`, `send_quote_email`: each needs `orders.send_invoice_email` /
  `orders.send_quote_email`, permissions that exist only for the send. One send per
  document unless the call says `resend`; a key sends only to an address on file for the
  customer (the customer and that customer's contacts), so a model that is talked into
  a recipient cannot mail a document out of the company; the refusal does not list the
  addresses that are on file. A quote waiting for approval, or flagged `requires_approval`
  and not yet approved, is refused. That is a check on the send, not an approval
  workflow: `change_quote` can still move the status. The first send of a draft invoice
  issues it, and is refused before sending (`no_posting_rule`, `period_closed`) when the
  posting could not follow. A failed send answers `failed` without the mail provider's
  own error text, which stays in the email log.

Known and accepted for now:

- A role that may both edit orders and send can point an order at another customer of the same
  company before its one send.
- Product text a service account writes (description, ratings, SEO fields) is stored as given,
  as it is for staff. An assistant that reads customer text can be talked into writing it.
- A change made through the chat reaches the API as the chat's service account, so the record
  itself (a stage change, an order edit) names no person. The person is kept in the audit log
  instead, one row per tool call that can change something (see "How step 4 is built").

Five tools stay marked `NO_CONTRACT` (`erp_assist/permissions.py`): `list_competitor_listings`,
`get_competitor_listing`, `update_competitor_listing`, `delete_competitor_listing`,
`list_price_history`. This release ships no such endpoint, so they fail for every caller already.

### Later: a per-user agent as a chat add-in

The long-term plan is that each staff member gets their own agent instance (its own workspace,
memory and skills) inside the chat, supplied by a separate agent product plugged in as a chat
add-in. The chat page stays; the add-in replaces what answers.

That is B, arriving by another route: a per-user agent must reach the ERP as that user. Nothing
in this plan has to change for it. The agent is one more MCP client of `/mcp/`, and the only new
piece is the credential: a short-lived token for the signed-in person, valid only on the MCP
path. Not needed for the first release; steps 1 to 6 must not make it harder. Two rules follow:

- The chat talks to the tools only through an MCP client, never by import (step 4), so the
  thing on the other side of the client can be swapped.
- Who a call acts as is decided by the credential on that call (step 1), never by process-wide
  state.

## Steps

| # | Step | Depends on the open decision |
| :--- | :--- | :--- |
| 1 | `erp_assist`: the HTTP client is chosen per call (`use_client`), so one server process can serve callers with different credentials and never shares a lookup cache between them | no |
| 2 | Each tool declares the permissions it needs; a test fails for a tool that declares none; `tools_visible_to(permissions)` | no |
| 3 | The server at `/mcp/`, as the add-on `golden_erp.addons.mcp_server`: pass-through auth, per-caller tool list, off unless enabled | no |
| 4 | Staff chat as an MCP client (a `staff-chat` service role), behind a setting; the in-process path stays one release | decided: A |
| 5 | The tool library joins the add-on, `mcp` becomes an extra, import alias. The chat's in-process imports go one release later | no |
| 6 | Deployments drop their wrappers, allowlists and the chat's shared key | no |

## Risks and how each is checked

- **A caller sees another caller's data through a cache.** `ERPClient.lookup_cache` holds brands,
  categories, warehouses and price lists for the life of the client. With one shared client that
  cache would cross callers whose roles differ. Step 1 gives each credential its own client; a
  test proves two callers do not share one.
- **A tool is listed for a caller who cannot use it, or hidden from one who can.** The
  declarations in step 2 are not written by hand. A test reads every API request each tool can
  make from its source, asks the API's own permission check what each needs, and fails with the
  corrected entry when the table differs. It then sends every one of those requests to the real
  API as a service account: holding exactly the declared permissions it is never refused, and
  holding none it is.
- **The add-on leaks into core.** A test starts the project with the add-on off and `mcp`
  not importable, and fails if any core module imports the add-on (step 3 for the server, step 5
  for the tool library and the chat).
- **The `/mcp/` path widens the attack surface of a deployment that does not want it.** Off by
  default; when on, the same key and token checks as the rest of `/api/`, run by the same
  classes. Like the API's own endpoints it has no rate limit on failed sign-ins: that stays the
  reverse proxy's job, and is a known gap for both.
- **Long tool calls on the web workers.** Tool calls are API calls the same workers already
  serve; the chat already makes them. Streaming responses are not used (stateless JSON).
