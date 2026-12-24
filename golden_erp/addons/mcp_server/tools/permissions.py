"""What each tool needs from the API, in the API's own terms.

One entry per ``@mcp.tool``: the model permissions a service account must hold
for every request the tool can make (``orders.view_order``,
``purchasing.add_purchaseorder``). A server uses it to show a caller only the
tools its roles can use (:func:`tools_visible_to`).

This table is a convenience for the model, not the gate. The gate is the API,
which checks every request against the caller's roles whatever a tool list
said.

Three kinds of entry:

- a tuple of permissions: the caller needs all of them;
- ``()``: the tool only reads the public catalog, which the API serves to
  anyone (a caller without ``products.view_product`` gets the storefront's
  rows and fields, not the staff ones);
- :data:`NO_CONTRACT`: no set of permissions makes the tool work for a service
  account. Only a staff principal can use it.

The table is not maintained by hand. ``erp_assist/tests/test_permissions.py``
derives it again from the tools' source and the API's permission check, and
fails with the corrected entry when the two differ. Adding a tool, or a call
inside one, means updating the entry the test prints.
"""

from __future__ import annotations

from collections.abc import Collection

#: The API refuses the tool to every service account, whatever it holds.
#: Today that is only the tools whose endpoint this release does not ship
#: (competitor listings, price history).
NO_CONTRACT = None

TOOL_PERMISSIONS: dict[str, tuple[str, ...] | None] = {
    # ---- Products ----
    "list_products": (),
    "find_product": (),
    "get_product": (),
    "create_product": ("products.add_product",),
    "update_product": ("products.change_product",),
    "set_product_visibility": ("products.change_product",),
    "list_variants": ("products.view_productvariant",),
    "find_variant_by_sku": ("products.view_productvariant",),
    "get_variant": ("products.view_productvariant",),
    "update_variant": ("products.change_productvariant",),
    "update_variant_price": ("products.change_productvariant",),
    "bulk_update_variants": ("products.change_productvariant",),
    "bulk_update_variant_prices": ("products.change_productvariant",),
    "list_brands": (),
    "find_brand": (),
    "get_brand": (),
    "create_brand": ("products.add_brand",),
    "update_brand": ("products.change_brand",),
    "list_categories": (),
    "find_category": (),
    "get_category": (),
    # ---- Pricing ----
    "list_price_lists": ("pricing.view_pricelist",),
    "find_price_list": ("pricing.view_pricelist",),
    "get_price_list": ("pricing.view_pricelist",),
    "list_price_list_items": ("pricing.view_pricelistitem",),
    "create_price_list_item": ("pricing.add_pricelistitem",),
    "get_price_list_item": ("pricing.view_pricelistitem",),
    "update_price_list_item": ("pricing.change_pricelistitem",),
    "delete_price_list_item": ("pricing.delete_pricelistitem",),
    "list_price_history": NO_CONTRACT,
    "list_competitor_listings": NO_CONTRACT,
    "get_competitor_listing": NO_CONTRACT,
    "update_competitor_listing": NO_CONTRACT,
    "delete_competitor_listing": NO_CONTRACT,
    # ---- Inventory ----
    "list_warehouses": ("inventory.view_warehouse",),
    "find_warehouse": ("inventory.view_warehouse",),
    "get_warehouse": ("inventory.view_warehouse",),
    "list_stock": ("inventory.view_warehousestock",),
    "get_stock_record": ("inventory.view_warehousestock",),
    "get_stock_for_variant": ("inventory.view_warehousestock",),
    "set_stock_quantity": (
        "inventory.add_warehousestock",
        "inventory.change_warehousestock",
        "inventory.view_warehousestock",
    ),
    "update_stock_record": ("inventory.change_warehousestock",),
    "list_low_stock": ("inventory.view_warehousestock",),
    # ---- Customers ----
    "list_customers": ("customers.view_customer",),
    "find_customer": (
        "customers.view_customer",
        "parties.view_party",
    ),
    "get_customer": ("customers.view_customer",),
    "create_customer": (
        "customers.add_customer",
        "customers.view_customer",
        "parties.view_party",
    ),
    "update_customer": ("customers.change_customer",),
    "list_customer_addresses": ("customers.view_customeraddress",),
    "get_customer_address": ("customers.view_customeraddress",),
    "create_customer_address": (
        "customers.add_customeraddress",
        "customers.view_customer",
        "parties.view_party",
    ),
    "update_customer_address": ("customers.change_customeraddress",),
    "delete_customer_address": ("customers.delete_customeraddress",),
    # ---- Parties ----
    "find_party": (
        "customers.view_customer",
        "parties.view_party",
    ),
    "get_party": ("parties.view_party",),
    "list_parties": ("parties.view_party",),
    "create_party": (
        "customers.view_customer",
        "parties.add_party",
        "parties.view_party",
    ),
    "add_party_email": ("parties.add_partyemail",),
    "add_party_phone": ("parties.add_partyphone",),
    "list_party_relationships": ("parties.view_partyrelationship",),
    "create_party_relationship": ("parties.add_partyrelationship",),
    "find_staff": ("crm.view_task",),
    "my_overdue": ("crm.view_task",),
    "my_day": ("crm.view_task",),
    "list_engagements": (
        "crm.view_engagement",
        "crm.view_task",
    ),
    "find_engagement": ("crm.view_engagement",),
    "get_engagement": ("crm.view_engagement",),
    "draft_follow_up": ("crm.view_engagement",),
    "create_task": (
        "crm.add_task",
        "crm.view_engagement",
        "crm.view_task",
    ),
    "list_tasks": ("crm.view_engagement", "crm.view_task",),
    "complete_task": ("crm.change_task", "crm.view_task",),
    "cancel_task": ("crm.change_task", "crm.view_task",),
    "reschedule_task": ("crm.change_task", "crm.view_task",),
    "log_communication": ("communications.add_communication", "crm.view_engagement",),
    "move_stage": ("crm.change_engagement", "crm.view_engagement", "crm.view_stage",),
    "win_engagement": ("crm.change_engagement", "crm.close_engagement", "crm.view_engagement",),
    "lose_engagement": ("crm.change_engagement", "crm.close_engagement", "crm.view_engagement",),
    "list_crm_reports": ("crm.view_engagement",),
    "crm_funnel_report": (
        "crm.view_engagement",
        "crm.view_task",
        "crm.view_touchpoint",
    ),
    "crm_stage_report": (
        "crm.view_engagement",
        "crm.view_task",
        "crm.view_touchpoint",
    ),
    "crm_follow_up_report": (
        "crm.view_engagement",
        "crm.view_task",
        "crm.view_touchpoint",
    ),
    # ---- Orders ----
    "list_orders": ("orders.view_order",),
    "get_order": ("orders.view_order",),
    "update_order": (
        "orders.change_order",
        "orders.view_order",
    ),
    "update_order_status": ("orders.change_order",),
    "send_order_confirmation": ("orders.send_order_confirmation", "orders.view_order",),
    "convert_order_to_invoice": (
        "orders.add_salesinvoice",
        "orders.change_order",
        "orders.view_order",
        "orders.view_salesinvoice",
        "payments.change_payment",
    ),
    "duplicate_order": (
        "orders.add_order",
        "orders.view_order",
    ),
    "recalculate_order_totals": ("orders.change_order",),
    "recalculate_invoice_totals": ("orders.change_salesinvoice",),
    "create_order": (
        "customers.view_customer",
        "orders.add_order",
        "orders.add_orderlineitem",
        "orders.change_order",
        "parties.view_party",
        "products.view_productvariant",
    ),
    "create_invoice": (
        "customers.view_customer",
        "orders.add_order",
        "orders.add_orderlineitem",
        "orders.add_salesinvoice",
        "orders.change_order",
        "orders.change_salesinvoice",
        "orders.view_order",
        "orders.view_salesinvoice",
        "parties.view_party",
        "payments.change_payment",
        "products.view_productvariant",
    ),
    "list_invoices": ("orders.view_salesinvoice",),
    "get_invoice": ("orders.view_salesinvoice",),
    "update_invoice": ("orders.change_salesinvoice",),
    "list_payments": ("payments.view_payment",),
    "get_payment": ("payments.view_payment",),
    "record_invoice_payment": (
        "orders.view_salesinvoice",
        "payments.record_payment",
        "payments.view_payment",
    ),
    "refund_payment": ("payments.refund_payment", "payments.view_payment",),
    "send_invoice_email": ("orders.send_invoice_email", "orders.view_salesinvoice",),
    "send_quote_email": ("orders.send_quote_email", "orders.view_quote",),
    "create_order_line": (
        "orders.add_orderlineitem",
        "orders.change_order",
        "products.view_productvariant",
    ),
    "delete_order_line": (
        "orders.change_order",
        "orders.delete_orderlineitem",
        "orders.view_orderlineitem",
    ),
    "list_order_lines": ("orders.view_orderlineitem",),
    "get_order_line": ("orders.view_orderlineitem",),
    "update_order_line": ("orders.change_orderlineitem",),
    "list_sub_orders": ("orders.view_suborder",),
    "get_sub_order": ("orders.view_suborder",),
    "update_sub_order": (
        "orders.change_order",
        "orders.change_suborder",
        "orders.view_suborder",
    ),
    "list_quotes": ("orders.view_quote",),
    "get_quote": ("orders.view_quote",),
    "create_quote": (
        "customers.view_customer",
        "orders.add_quote",
        "orders.add_quotelineitem",
        "orders.change_quote",
        "parties.view_party",
        "products.view_productvariant",
    ),
    "duplicate_quote": (
        "orders.add_quote",
        "orders.view_quote",
    ),
    "recalculate_quote_totals": ("orders.change_quote",),
    "update_quote": (
        "orders.change_quote",
        "orders.view_quote",
    ),
    "delete_quote": ("orders.delete_quote",),
    "list_quote_lines": ("orders.view_quotelineitem",),
    "get_quote_line": ("orders.view_quotelineitem",),
    "convert_quote_to_order": (
        "crm.change_engagement",
        "orders.add_order",
        "orders.change_quote",
        "orders.view_order",
    ),
    "create_quote_line": (
        "orders.add_quotelineitem",
        "orders.change_quote",
        "products.view_productvariant",
    ),
    "delete_quote_line": (
        "orders.change_quote",
        "orders.delete_quotelineitem",
        "orders.view_quotelineitem",
    ),
    # ---- Purchasing ----
    "list_suppliers": ("purchasing.view_supplier",),
    "find_supplier": ("purchasing.view_supplier",),
    "get_supplier": ("purchasing.view_supplier",),
    "create_supplier": ("purchasing.add_supplier",),
    "update_supplier": ("purchasing.change_supplier",),
    "list_purchase_orders": ("purchasing.view_purchaseorder",),
    "get_purchase_order": ("purchasing.view_purchaseorder",),
    "duplicate_purchase_order": (
        "purchasing.add_purchaseorder",
        "purchasing.view_purchaseorder",
    ),
    "recalculate_purchase_order_totals": ("purchasing.change_purchaseorder",),
    "update_purchase_order": (
        "purchasing.change_purchaseorder",
        "purchasing.view_purchaseorder",
    ),
    "list_po_lines": ("purchasing.view_polineitem",),
    "get_po_line": ("purchasing.view_polineitem",),
    "update_po_line": ("purchasing.change_polineitem",),
    "create_purchase_order": (
        "products.view_productvariant",
        "purchasing.add_polineitem",
        "purchasing.add_purchaseorder",
        "purchasing.change_purchaseorder",
        "purchasing.view_supplier",
    ),
    "create_po_line": (
        "products.view_productvariant",
        "purchasing.add_polineitem",
        "purchasing.change_purchaseorder",
    ),
    "delete_po_line": (
        "purchasing.change_purchaseorder",
        "purchasing.delete_polineitem",
        "purchasing.view_polineitem",
    ),
    "list_receipts": ("purchasing.view_poreceipt",),
    "get_receipt": ("purchasing.view_poreceipt",),
    "create_receipt": ("purchasing.add_poreceipt",),
    "receive_purchase_order": (
        "purchasing.receive_purchaseorder",
        "purchasing.view_poreceipt",
        "purchasing.view_purchaseorder",
    ),
    "update_receipt": ("purchasing.change_poreceipt",),
    "get_default_supplier": (
        "products.view_supplierproduct",
        "purchasing.view_supplier",
    ),
    "set_default_supplier": (
        "products.add_supplierproduct",
        "products.change_supplierproduct",
        "products.view_supplierproduct",
        "purchasing.view_supplier",
    ),
    "list_supplier_products": ("products.view_supplierproduct",),
    "update_supplier_product": ("products.change_supplierproduct",),
    "list_shipment_groups": (
        "orders.view_orderlineitem",
        "orders.view_shipmentgroup",
    ),
    "create_shipment_group": (
        "orders.add_shipmentgroup",
        "orders.change_orderlineitem",
        "orders.view_orderlineitem",
        "orders.view_shipmentgroup",
    ),
    "update_shipment_group": ("orders.change_shipmentgroup",),
    "move_order_lines": (
        "orders.change_orderlineitem",
        "orders.view_orderlineitem",
        "orders.view_shipmentgroup",
    ),
    "create_purchase_order_for_shipment": (
        "orders.view_orderlineitem",
        "orders.view_shipmentgroup",
        "products.view_productvariant",
        "products.view_supplierproduct",
        "purchasing.add_polineitem",
        "purchasing.add_purchaseorder",
        "purchasing.change_purchaseorder",
        "purchasing.view_polineitem",
        "purchasing.view_purchaseorder",
        "purchasing.view_supplier",
    ),
    "list_pick_tickets": ("fulfillment.view_pickticket",),
    "get_pick_ticket": ("fulfillment.view_pickticket",),
    "create_pick_ticket": (
        "fulfillment.add_pickticket",
        "fulfillment.add_pickticketline",
        "fulfillment.view_pickticket",
        "inventory.view_warehousestock",
        "orders.view_order",
        "orders.view_shipmentgroup",
    ),
    "update_pick_ticket": (
        "fulfillment.change_pickticket",
        "fulfillment.view_pickticket",
    ),
}


def permissions_for(tool: str) -> tuple[str, ...] | None:
    """The permissions ``tool`` needs. ``KeyError`` for a tool with no entry."""
    return TOOL_PERMISSIONS[tool]


def tools_visible_to(permissions: Collection[str] | None) -> set[str]:
    """The tools a caller can use.

    ``permissions`` is every model permission a service account holds through
    its roles (``app_label.codename``). ``None`` means a staff principal, which
    the API does not hold to a contract: it sees every tool.
    """
    if permissions is None:
        return set(TOOL_PERMISSIONS)
    held = set(permissions)
    return {
        tool
        for tool, needed in TOOL_PERMISSIONS.items()
        if needed is not None and held.issuperset(needed)
    }
