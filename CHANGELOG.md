# Changelog

All notable changes to Fincas are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Fincas uses
[semantic versioning](https://semver.org/) as described in
[docs/upgrading.md](docs/upgrading.md). Each release also has full notes in
[docs/releases/](docs/releases/): what to do before upgrading, behavior
changes, known limitations and the migration list.

## Unreleased

## 0.6.0

The assistant and the API can now record payments and refunds, email an
invoice or a quote, receive goods against a purchase order, mark a deal won
or lost, work tasks and log conversations. Four migrations (three add
permissions only; the fourth also replaces an index on payments); no new
settings or secrets. **A chat role built with `staff_chat_role()` gains
permissions at the next `sync_roles`**: read "On upgrade" below before
deploying. The `addons` and `erp_assist` import aliases, announced for
removal in this release, stay through 0.6.x and are removed in 0.7.0. Full
notes: [docs/releases/v0.6.0.md](docs/releases/v0.6.0.md).

### Added

- **Record a payment and a refund through the API and the assistant.**
  `POST /api/v1/orders/sales-invoices/<id>/record-payment/` and
  `POST /api/v1/payments/payments/<id>/refund/` are the API side of the
  invoice page's "Record payment" and "Refund", through the same services
  (balance check, fiscal-period check, ledger posting, invoice and order
  settled). Both take an idempotency key; a retry answers 200 with the row
  already recorded. Each has a permission of its own,
  `payments.record_payment` and `payments.refund_payment` (migration
  `payments.0004`): a service role must be given them, and holding
  `add_payment` or `change_salesinvoice` is not enough. Staff are not
  affected. The assistant gains `record_invoice_payment`, `refund_payment`,
  `list_payments` and `get_payment`; the two that write need `confirm=True`.
  Until now a check could only be booked on the screen.

- **Receive goods and close a deal through the assistant.** Two actions that
  were closed to every service account now open to a role that is granted
  a permission made for each (migrations `purchasing.0003`, `crm.0021`):
  `POST .../purchase-orders/<id>/receive/` needs
  `purchasing.receive_purchaseorder` (it moves stock and posts to the
  ledger, so `change_purchaseorder` and `add_poreceipt` do not reach it),
  and an engagement's `win` / `lose` need `crm.close_engagement`. `reopen`
  still needs a signed-in person. Staff are not affected. The assistant
  gains `receive_purchase_order` (per-line quantities through the receiving
  service; a retried call finds its receipt instead of receiving twice),
  `win_engagement` and `lose_engagement`, all needing `confirm=True`.
  `receive_purchase_order` previews the PO and its lines first, and a key
  may not receive against a purchase order still in draft or waiting for
  approval. `create_receipt` is unchanged and now says plainly that it
  records a bare header: no lines, no stock.
  **On upgrade:** a deployment that builds its chat role with
  `staff_chat_role()` gains `purchasing.receive_purchaseorder` and
  `crm.close_engagement` (and the payment and send permissions above) at the
  next `sync_roles`. To keep the assistant from any of them, name them in
  `staff_chat_role(without=[...])`.
  The receive endpoint now answers 200 with `"replayed": true`, not 201,
  when the idempotency key was already used.

- **Work tasks and log conversations through the assistant.** `list_tasks`,
  `complete_task`, `cancel_task`, `reschedule_task` and `log_communication`.
  A task's `complete`, `cancel` and `reopen` actions were closed to service
  accounts and now need `crm.change_task` (they are edits of the task, as
  rescheduling by PATCH already was). `log_communication` records a call,
  a meeting, a note or a message someone sent themselves on a deal or a
  contact; it sends nothing. The four that write need `confirm=True`.
  **On upgrade:** a chat role built with `staff_chat_role()` gains
  `crm.change_task` and `communications.add_communication` at the next
  `sync_roles` (`change_task` also reaches the task `reopen` action and
  reassigning by PATCH); name them in `without=[...]` to withhold them.

- **Email an invoice or a quote through the API and the assistant.**
  `POST /api/v1/orders/sales-invoices/<id>/send-email/` and
  `POST /api/v1/orders/quotes/<id>/send-email/` are the API side of the
  "Email" button on both pages, through the same services (PDF attached,
  logged; a draft invoice is issued by its first send). A document already
  sent answers `already_sent` and sends nothing unless the body says
  `resend`. A key (a service account, or the legacy shared key) sends only
  to an address on file for the customer; staff may type any address, as on
  the screen, and a contact counts only when it belongs to the document's
  customer. A quote waiting for approval, or flagged `requires_approval`
  and not yet approved, is refused (a check on this action, not an approval
  workflow: the status transition is still open to whoever may edit quotes).
  A draft invoice in a company with no invoice posting rule answers 409
  `no_posting_rule` before anything is sent. Each has its own
  permission, `orders.send_invoice_email` and `orders.send_quote_email`
  (migration `orders.0011`). The assistant gains `send_invoice_email` and
  `send_quote_email`, both needing `confirm=True`.

### Fixed

- Two payments recorded by hand may carry the same reference. The
  one-row-per-gateway-transaction constraint also covered typed check
  numbers, so the second customer whose check was number 1042 got a server
  error on the invoice page. Gateway payments keep the constraint.
- A retried "record payment" or "refund" that arrives while the first
  attempt is still running no longer records twice: the idempotency key is
  checked again once the invoice (or the payment) is locked.
- Receiving against a purchase order: a retry that arrived while the first
  attempt was still running could record the delivery twice (the
  idempotency key is now checked again once the order is locked); a
  warehouse id that was not a UUID, or a quantity of `NaN`, `Infinity` or
  `1e30`, was a server error and is now a 400; and another company's
  warehouse id is answered "Unknown warehouse", as a made-up one is.
- Emailing a draft invoice from the invoice page in a company with no
  sales-invoice posting rule sent the email and then failed, so the customer
  had the invoice and the ERP had no record of it. The rule is now checked
  before anything goes out.
- An invoice's `paid_date` is the date of the payment that paid it off, not
  the day the payment was typed in. A check recorded in December for an
  August deposit had stamped the invoice paid in December.

## 0.5.1

A security release: dependency changes only, no Fincas code changed. No
migrations and no new settings or secrets. **Re-lock your requirements when
upgrading**: a project that pins pypdf itself must move that pin to 7.2 or
later. Full notes: [docs/releases/v0.5.1.md](docs/releases/v0.5.1.md).

### Security

- **pypdf 7.2 or later is now required** (`pypdf>=7.2,<8`; was `>=6.19,<7`).
  CVE-2026-150312 (GHSA-vxwm-8m4v-3m2w), memory exhaustion on a crafted PDF,
  is fixed only in pypdf 7.2.0 and later, and 0.5.0 capped pypdf below 7.
  Fincas reads PDFs with pypdf only in the `auto_match_docs` command; that
  code needed no change (#291).
- Storefront build: `domutils` is held at 4.1.2 and `postcss-selector-parser`
  at 6.1.6 by overrides, the fixed versions for advisories published on
  2026-12-23 (GHSA-67xj-gfww-g738 and GHSA-rj75-hqrm-r3gf among them), and
  the transitive `semver` moves to 7.8.6 (GHSA-rfgr-cjwv-66j6). They are
  build-time dependencies; nothing in the Python package changes (#288,
  #291).
- Not fixed: CVE-2026-137940 (Pillow `ImageMath`) has no fixed Pillow
  release yet. Nothing in Fincas calls `ImageMath` (#288).

### Changed

- The storefront moves to Qwik and Qwik City 1.20.5 and
  `@supabase/supabase-js` 2.120.1, with patch updates to its lint and test
  toolchain (#286, #289).

## 0.5.0

The first release from `main` since 0.4.3: **Django 6.1** and the other Python
dependency majors, which the 0.4.4 to 0.4.8 releases held back, plus one
payment fix. Everything in 0.4.8 is in it. No migrations beyond 0.4.8's and no
new settings or secrets. **Re-lock your requirements when upgrading**: a
project that pins Django itself must move that pin to 6.1. Full notes:
[docs/releases/v0.5.0.md](docs/releases/v0.5.0.md).

### Fixed

- Two simultaneous `POST /api/v1/orders/orders/` requests for one Stripe
  PaymentIntent no longer leave one of them with a 400. When the other request
  committed between this one's lookup and its validation, the serializer's
  unique check on `stripe_payment_intent_id` refused it, although the payment
  did produce an order; it now gets that order back with 200, as the other two
  windows of the race already did. Only when that check is the whole error:
  any other validation error, or an intent held by another company's order,
  is still a 400 (#271).
- Storefront: text and controls take their colours from the theme tokens, so
  every theme skin keeps readable contrast (#275).
- Storefront build: `css-what` is held at 8.1.0 by an override, the fixed
  version for three advisories published on 2026-12-10 (GHSA-4x64-245j-54h4,
  GHSA-2xp8-p559-r942, GHSA-9j36-46c5-8qff). It is a build-time dependency
  (svgo, through Qwik City); nothing in the Python package changes (#283).

### Changed

- **Django 6.1 is now required** (`django>=6.1.2,<6.2`; was 6.0). Fincas uses
  none of the 6.1 removals. The `EMAIL_*` → `MAILERS` deprecation stays a
  warning until Django 7 (#248).
  Django 6.1 needs PostgreSQL 15 or later (Fincas is tested on 17) and
  SQLite 3.37 or later. Three things to know when upgrading:
  - Pages and template fragments cached with a `Vary` key miss once after the
    upgrade (Django 6.1 changed those cache keys).
  - Django 6.1 turns the transitional setting
    `SIGNED_COOKIE_LEGACY_SALT_FALLBACK` off by default. Fincas sets no signed
    cookies of its own; a project that does should read Django's note.
  - Running with `-W error` now fails on `RemovedInDjango2028Warning`: several
    models override `from_db()` without the new `fetch_mode` argument, and
    the fallback API signing key (used only when `API_JWT_SIGNING_KEY` is
    unset) calls `salted_hmac()` without an explicit algorithm. Both keep
    working on 6.1; they are warnings, not errors.
- Other dependency majors that needed no code change:
  - django-filter 26 (`>=26.2,<27`)
  - easypost 10 (`>=10.8,<11`)
  - django-anymail 15 (`>=15.2,<16`). Since 14.0, Mailgun refuses a Unicode
    local part in `from_email` (#248).
- The storefront moves to:
  - ESLint 10 and `@eslint/js` 10
  - globals 17
  - `@types/node` 26
  - TypeScript 6.0
  - vite-tsconfig-paths 6

  Vite 8 and TypeScript 7 wait on upstream: Qwik 1.20 pins `vite <8`, and
  typescript-eslint caps TypeScript below 6.1 (#247).
- CI actions move to their new majors (#246):
  - checkout 7
  - setup-python 7
  - upload-artifact 7 and download-artifact 8
  - setup-buildx 4
  - gitleaks 3
- Internal: `parties.merge` imports the `party_merged` / `party_unmerged`
  signals directly; they are sent as before (#277).

## 0.4.8

One MCP door for every assistant: the ERP can serve the assistant tools over
the Model Context Protocol at `/mcp/`, each caller signed in with its own key,
and the staff chat can use that door too. Both are off by default. One
migration (`orders.0010`, a new permission). v0.4.7 plus these changes;
Django stays on 6.0, and **`mcp` moves from 1 to 2 and becomes an extra**
(see Changed). Full notes: [docs/releases/v0.4.8.md](docs/releases/v0.4.8.md).

### Added

- **The MCP server add-on (off by default).** List
  `golden_erp.addons.mcp_server.plugin.McpServerPlugin` in `GOLDEN_PLUGINS` and
  the ERP serves the assistant tools over the Model Context Protocol at
  `/mcp/`. A caller signs in with its own ERP key or a bearer minted from one;
  every tool call reaches the API with that credential, and `tools/list` shows
  a service account only the tools its roles can use. The add-on holds no key
  of its own. Setting: `MCP_SERVER_API_BASE_URL`. See
  [docs/mcp-single-door.md](docs/mcp-single-door.md).
- **The staff chat can get its tools from the MCP server.** With
  `CHAT_TOOLS_VIA_MCP=1` the chat lists and calls tools over MCP, signed in
  with the key of its own service account (`CHAT_MCP_API_KEY`), instead of
  calling the tool library in-process with `GOLDEN_ERP_API_KEY`. What the
  chat can do is then that account's role:
  `golden_erp.addons.mcp_server.roles.staff_chat_role()` returns one holding
  every permission a tool needs. Off by default; the in-process path stays
  for one release.
- **The chat records who asked for a change.** Every chat tool call that is
  not a read writes a `core.AuditLog` row (`chat_tool_call`) with the
  signed-in person, the session, the tool and its arguments.
- **`fincas[mcp]` extra.** The `mcp` library is no longer installed with the
  core package. Only the MCP server add-on and the staff chat's in-process
  tools need it. The container image still installs it.
- **Plugins can serve an ASGI application.** `BasePlugin.get_asgi_mounts()`
  returns `{"/prefix/": app}`; `config/asgi.py` puts a dispatcher in front of
  Django only when some plugin returns one. See docs/plugins.md, "ASGI
  mounts".
- **The tool library can serve callers with different credentials.**
  `core.use_client` makes one client current for a tool call, and
  `ClientPool` keeps one client (and one lookup cache) per caller credential.
  `ERPConfig.authorization` forwards a caller's whole `Authorization` value.
  The stdio server is unchanged.
- **Every assistant tool says which permissions it needs.**
  `permissions.TOOL_PERMISSIONS` lists, for each tool, the model permissions a
  service account must hold to use it, and `tools_visible_to(permissions)`
  returns the tools a caller can use. Five tools are marked `NO_CONTRACT`:
  their endpoint is not in this release. A test derives the table from the
  tools' source and the API's permission check, then sends every request to
  the API to confirm it.

### Changed

- **The assistant tool library moved into the MCP server add-on, and `mcp` is
  an extra.** `erp_assist` is now `golden_erp.addons.mcp_server.tools`. The old
  name still imports the same modules and warns; it is removed in v0.6.0.
  `python -m erp_assist.mcp_adapter` becomes
  `python -m golden_erp.addons.mcp_server.tools.mcp_adapter`. **When
  upgrading:** install `fincas[mcp]` if you enable the MCP server add-on, or
  if the staff chat still calls its tools in-process (`CHAT_TOOLS_VIA_MCP`
  off). Without it the project runs, the chat answers without ERP tools, and
  the system check `chat.W001` says so.
- **mcp 2** (`mcp>=2.3,<3` in the `mcp` extra; was `mcp>=1.0,<2` in the core
  dependencies). The SDK removed `mcp.server.fastmcp` in 2.0; the adapter
  builds its server from `mcp.server.mcpserver`. The tools register as
  before. Code of your own that imports `mcp.server.fastmcp` has to change.
- **A service account can write the catalog, move an engagement's stage and
  send an order confirmation, when its role says so.** Product create and
  update and delete were staff-only; they now also accept a service account
  whose role holds `products.add_product` / `change_product` /
  `delete_product`, inside its pinned company (the storefront identity still
  cannot). A service account whose role holds `products.view_product` now
  reads its company's whole catalog, hidden products and costs included;
  before, it read the public catalog only. The engagement `move` action needs
  `crm.change_engagement`. An order's `send-confirmation` needs the new
  permission `orders.send_order_confirmation` (migration `orders.0010`);
  `change_order` does not grant it, and a service account is refused for an
  incomplete, canceled, declined or disputed order. No existing role gains a
  write until one of these is added to it in `GOLDEN_ROLES`.
- **`confirmation_sent_at` on an order is read-only in the API**, and two
  simultaneous `send-confirmation` requests send one email. An order's
  `customer` and a product's `related_products` must belong to the caller's
  company.

## 0.4.7

A fix for payments reported twice at the same moment. No migration, no new
settings. v0.4.6 plus this change; the dependency ranges are unchanged
(Django 6.0, mcp 1). Full notes: [docs/releases/v0.4.7.md](docs/releases/v0.4.7.md).

### Fixed

- Two simultaneous requests recording the same payment no longer end in a 500.
  The pay-by-link reconcile endpoint (`.../sales-invoices/by-token/<token>/reconcile/`)
  handled two `processing` deliveries for one PaymentIntent with a
  check-then-insert, so the second could hit the `uniq_payment_txn` constraint
  and roll back the invoice status update with it; it now uses `get_or_create`,
  as the `paid` event already did. `POST /api/v1/payments/payments/` had the
  same race on `payment_number` and on `transaction_id`: the request that
  loses now gets the stored payment back with 200 when it is the same payment
  (same order, amount, type and status), and 409 `payment_conflict` when the
  stored row is a different one, so a payment is never reported recorded when
  it was not. Any other integrity error still surfaces.

## 0.4.6

The assistant can work an order's fulfilment: default vendors, split
shipments, a drop-ship purchase order for one shipment, and pick tickets. No
migration. v0.4.5 plus this change; the dependency ranges are unchanged
(Django 6.0, mcp 1). Full notes: [docs/releases/v0.4.6.md](docs/releases/v0.4.6.md).

### Added

- **The assistant can work an order's fulfilment.** New `erp_assist` tools
  for the default vendor of an item (`get_default_supplier`,
  `set_default_supplier`, `list_supplier_products`, `update_supplier_product`),
  split shipments (`list_shipment_groups`, `create_shipment_group`,
  `update_shipment_group`, `move_order_lines`), a draft drop-ship purchase
  order for one shipment (`create_purchase_order_for_shipment`, which refuses
  a second PO for the same shipment) and pick tickets (`list_pick_tickets`,
  `get_pick_ticket`, `create_pick_ticket`, `update_pick_ticket`).
- `GET/POST/PATCH /api/v1/orders/shipment-groups/`: the shipments an order is
  split into. An order's detail now lists them (`shipment_groups`). There is
  no DELETE. `POST .../shipment-groups/<id>/move-lines/` moves order lines
  into a shipment, all or none.
- `POST /api/v1/fulfillment/pick-tickets/for-shipment/` finds or creates the
  pick ticket for one shipment of an order, with its lines and bin locations:
  the same ticket the order editor's button makes. In a service account's
  contract it needs `view_pickticket`, `add_pickticket`, `add_pickticketline`,
  `view_order` and `view_warehousestock`. The ticket's warehouse always
  belongs to the order's company.
- Filters: `shipment_group` on order lines; `order` and `shipment_group` on
  purchase orders and pick tickets.
- A service account holding `parties.view_party` and `customers.view_customer`
  may call `parties/match/` (free-text customer and party lookup). It was
  refused for every service account, so a restricted assistant key could not
  resolve a customer by name.

### Fixed

- `POST /api/v1/fulfillment/pick-tickets/` no longer requires `ticket_number`:
  it is assigned by the server when omitted.
- The API refuses to move an order line into a shipment of another order, or
  to move a line whose fulfilment has started (on a purchase order or pick
  ticket, or shipped): the rules the order editor already applied.
- An order line can no longer be moved to another order through the API.
- A purchase order created or edited through the API can no longer point at
  another company's sales order, shipment, supplier or warehouse.

## 0.4.5

The assistant can create every document, and a service account's contract can
cover custom actions. No migration. v0.4.4 plus these two changes; the
dependency ranges are unchanged (Django 6.0, mcp 1). Full notes:
[docs/releases/v0.4.5.md](docs/releases/v0.4.5.md).

### Changed

- **A service account's contract can cover custom actions.** A viewset now
  names, in `service_action_perms`, the model permissions that describe each
  writing `@action`; a service role holding all of them may call it. Until
  now every writing custom action was refused for every service account, so
  a role with `change_order` could edit an order but not recalculate it.
  Listed today: `transition` and `recalculate` (`change_` on the document;
  a sub-order's `transition` also needs `orders.change_order`) and
  `duplicate` (`view_` and `add_`) on quotes, orders and purchase orders;
  `transition` on pick tickets; `recalculate` on invoices;
  `convert-to-order` and `convert-to-invoice` (the permissions for
  everything they write: docs/identity-unification.md 2.6). An action that
  is not listed (`send-confirmation`, a purchase order's `receive`, the CRM
  actions) is still refused. **Check your service roles:** a role that
  already holds these permissions gains the matching actions on upgrade,
  including status changes, which emit the document's webhooks.

### Added

- **The assistant can create every document.** New `erp_assist` tools:
  `create_order`, `create_order_line`, `delete_order_line`, `create_invoice`
  (order plus draft invoice in one call), `list_invoices`, `get_invoice`,
  `update_invoice`, `convert_quote_to_order`, `create_quote_line`,
  `delete_quote_line`, `create_purchase_order`, `create_po_line`,
  `delete_po_line`, `add_party_email`, `add_party_phone`,
  `list_party_relationships` and `create_party_relationship`. Order and quote
  lines may be free-form (no catalog item); a purchase-order line still names
  a variant. Every line is validated before the header is written, and
  `create_order` / `create_invoice` take an `idempotency_key`.

### Fixed

- `POST /api/v1/purchasing/purchase-orders/` no longer requires `po_number`:
  it is assigned by the server when omitted, as order and quote numbers are.
- The assistant's `create_quote` sends the customer's company, so it works
  for a caller with no company of its own (the legacy API key), and it no
  longer leaves an empty quote behind when a line is invalid.

## 0.4.4

Customer-deposit posting and order settlement for payments recorded through
the API, on the 0.4.3 dependency ranges. One migration
(`accounting.0004_deposit_account`). Full notes:
[docs/releases/v0.4.4.md](docs/releases/v0.4.4.md).

### Added

- Optional customer deposits: `DocumentPostingRule.deposit_account` on the
  payment rule (a liability). A payment with no invoice credits it instead of
  A/R; when the invoice the payment is linked to is issued, a
  `deposit_application` entry moves the amount to A/R (DR deposits, CR A/R),
  reversed again if the invoice or the payment is voided or the payment is
  moved. A refund of a deposit not yet applied debits deposits. Converting an
  order to its invoice links the order's held deposits to it. Set it with
  `manage.py posting_rules set --doc-type payment --deposit ACCOUNT`
  (`--no-deposit` clears it). Without it, postings are unchanged.
- `check_money` reports `deposit_overapplied` when a deposit account has a
  debit balance.
- `seed_demo_data` adds a "Customer Deposits" liability (2050) and names it on
  the demo payment rule.

### Fixed

- A payment created or updated through the REST API
  (`/api/v1/payments/payments/`) now recomputes its order's `amount_paid`,
  `balance_due` and `payment_status` (and its invoice's, when it has one) from
  the settled payments. Before, an API prepayment against an order left the
  order unpaid. A draft, void or canceled invoice keeps its status.
- A gateway charge with no invoice (`charge_with_idempotency`) settles the
  order the same way.

## 0.4.3

Release harness fixes only; the package behaves as 0.4.2. Full notes:
[docs/releases/v0.4.3.md](docs/releases/v0.4.3.md).

### Fixed

- The back-office journeys (`scripts/harness/run.sh`) pass on GitHub-hosted
  runners again: the sidebar helper waits for each page to load before the
  next click (R2.08, R5.04), and R7 reads the HubSpot fixture export from
  `golden_erp/addons/` (#242, #243).

## 0.4.2

Guest checkout end to end. Full notes: [docs/releases/v0.4.2.md](docs/releases/v0.4.2.md).

### Added

- Storefront guest checkout copies the cart lines onto the sales order
  (OP #3426). The order create takes `lines: [{variant, quantity}]`; the
  server prices each line from the variant's public price, totals the order,
  puts the lines in one shipment group, and checks stock without reserving it
  (preorder and backorder variants may be ordered without stock). Refusals are
  400 with stable codes, per line where it applies; nothing is created and no
  order number is used. The storefront shows the server's priced lines and
  totals, and marks refused cart lines with a way to fix them.
- Guest checkout is rate-limited per client IP: `GOLDEN_GUEST_ORDER_RATE`,
  default `10/minute` (DRF rate syntax; empty disables it), answering 429.
- Guest checkout honors an `Idempotency-Key` header (OP #3431), and the
  storefront sends one per checkout, so a retry after a timeout returns the
  order that was already placed (200) instead of creating a second one. The
  same key with any different stored detail (email, lines, address, PO,
  notes, payment method, coupon) is refused with 409 `idempotency_key_reused`
  rather than answered with the old order; a malformed key with 400
  `idempotency_key_invalid`; a same-key submit that waits more than 5 s for
  the first one with 503 `checkout_in_progress`. `CORS_ALLOW_HEADERS` now includes
  `idempotency-key`, and system check `core.W115` warns when a deployment's
  own `CORS_ALLOW_HEADERS` leaves it out (cross-origin checkout would fail).

### Changed

- **Breaking for custom storefronts that send `Idempotency-Key`:** it was
  ignored on guest checkout before. Now a key must be 16-200 characters of
  `A-Za-z0-9._:-` (else 400), and reusing one key for different checkouts
  within 24 hours is refused (409). Send one random key per checkout.
- **Breaking for custom storefronts:** a guest checkout without `lines` is
  refused (`lines_required`); the old `items` key is ignored. The guest
  response is now a narrow confirmation (priced lines, totals,
  `total_amount`) instead of the full staff order payload, which exposed
  costs, metadata and the buyer's IP address to the browser. The 503 for an
  instance without exactly one Company carries `code:
  guest_checkout_unavailable`.
- Guest orders no longer copy a client-sent `metadata` object; only the
  buyer fields (name, company, shipping address, payment method, coupon
  code) are kept, as strings of at most 1,000 characters. The order's
  `ip_address` is the client past `TRUSTED_PROXIES`, not the proxy.
- The storefront no longer says "no order was placed" after a timeout,
  network error or 5xx on checkout: the order may exist, and it tells the
  shopper that submitting the same cart again is safe.
- Guest checkout ignores a body `external_id`; only the `Idempotency-Key`
  header dedups a guest order. A non-string `email` is refused with 400
  instead of a server error.

### Fixed

- The `order.placed` webhook reported `total_amount` as `"0.00"` for every
  order: it read a field `Order` doesn't have. It now carries the order's
  `grand_total` (OP #3435), always with two decimal places. The key and
  payload version are unchanged. A
  guest checkout emits after its lines are priced, so its total is the real
  one; an order created header-first through the staff API emits on that
  first save, before lines exist, and still reports the header's total.
- Storefront: the disabled product-card button's accessible name now starts
  with its visible text ("Sold out: …", "Ask about …"), as axe-core 4.14
  requires.
- Storefront: removing the last cart line, or placing an order, no longer
  brings the old cart back from browser storage.

## 0.4.1

The first public release. Full notes: [docs/releases/v0.4.1.md](docs/releases/v0.4.1.md).

### Added

- First public release, published as open source under the MIT license on
  GitHub (`Logos-Flux/fincas`) and PyPI (`fincas`).
- Public documentation set: getting started, architecture, deployment
  (Docker Compose, systemd, Fly.io), upgrading and the deprecation policy, the
  CRM adapter wiring guide, and a documentation index.
- `SECURITY.md`, `CODE_OF_CONDUCT.md`, issue and pull request templates.

### Changed

- The distribution is published as `fincas`. The Python import name stays
  `golden_erp`, and every `GOLDEN_*` setting keeps its name.
- The bundled plugins moved from the top-level `addons` package to
  `golden_erp.addons`. Update `GOLDEN_PLUGINS` entries such as
  `addons.clickup.plugin.ClickUpPlugin` to
  `golden_erp.addons.clickup.plugin.ClickUpPlugin`.
- Test fixtures and demo data are brand-neutral.
- The ERP assistant's HTTP client reads `GOLDEN_ERP_API_KEY` and
  `GOLDEN_ERP_BASE`. Older deployment-specific variable names are no longer
  read: rename them before upgrading.
- New setting `GOLDEN_DEFAULT_COMPANY_NAME` (also read from the environment)
  names the company the order and quote editors preselect. Without it, they
  preselect only when exactly one company exists.
- Document emails are headed with the configured company name, and the
  invoice's order reference reads "Sales Order #".
- A storefront theme id that named a real company was renamed
  (`solar-industrial`); a stored old id falls back to the default theme.

### Fixed

- Order confirmation and shipping notification emails showed "Commerce" in
  their header instead of the configured company name; every document email
  now uses `ERP_BRAND["company_name"]`.

### Deprecated

- Importing the bundled plugins from the top-level `addons` package. A shim
  keeps the old paths working, with a `DeprecationWarning`, until they are
  removed in 0.6.0 under the
  [deprecation policy](docs/upgrading.md#deprecation-policy); switch to
  `golden_erp.addons.*`.

## 0.4.0

Party-based CRM (one record per person or organization, merge and erasure),
engagements and tasks, the CRM importer and adapters, the outbox, service
accounts for API callers, required production secrets (`core.E060`), and one
company per instance (`core.E070`). Full notes, including the steps to take
before upgrading: [docs/releases/v0.4.0.md](docs/releases/v0.4.0.md).
