"""Creating documents through the assistant: orders, invoices, quote lines,
purchase orders and party contact points, against the real DRF API.

Same in-process ASGI bridge as ``test_api_e2e`` (see its docstring for why
this is a TransactionTestCase).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx
from django.contrib.auth.models import User
from django.test import TransactionTestCase, override_settings

from config.asgi import application
from core.models import Company
from customers.models import Customer
from golden_erp.addons.mcp_server.tools import mcp_adapter
from golden_erp.addons.mcp_server.tools.core import ERPClient, ERPConfig, ERPValidationError
from golden_erp.addons.mcp_server.tools.core import orders as orders_core
from golden_erp.addons.mcp_server.tools.core import parties as parties_core
from golden_erp.addons.mcp_server.tools.core import purchasing as purchasing_core
from orders.models import Order, OrderLineItem, Quote, QuoteLineItem, SalesInvoice
from parties.models import Party, PartyEmail, PartyRelationship
from products.models import Product, ProductVariant
from purchasing.models import POLineItem, PurchaseOrder, Supplier

API_KEY = "erp-assist-create-key"

FREIGHT = {"item_name": "Freight", "unit_price_ex_tax": "3300.00"}


def run(coro):
    return asyncio.run(coro)


@override_settings(API_KEY=API_KEY)
class _AssistCase(TransactionTestCase):
    def setUp(self):
        User.objects.create_superuser(username="api-service-create", password=None)
        self.company = Company.objects.create(name="Example Supply, Inc")
        self.customer = Customer.objects.create(
            first_name="Ada", last_name="Lovelace", email="ada-create@example.com",
            company=self.company,
        )
        product = Product.objects.create(title="Widget", part_number="W-1", slug="widget-1")
        self.variant = ProductVariant.objects.create(
            product=product, sku="W-1-A", name="Widget A", retail_price=Decimal("25.00"),
        )
        config = ERPConfig(base_url="http://testserver", api_key=API_KEY)
        client = ERPClient.__new__(ERPClient)
        client._config = config
        client._http = httpx.AsyncClient(
            transport=httpx.ASGITransport(application),
            base_url="http://testserver",
            follow_redirects=True,
            headers={
                "Authorization": f"Api-Key {API_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        client.lookup_cache = ERPClient(config).lookup_cache
        self.client = client

    def tearDown(self):
        run(self.client._http.aclose())

    @property
    def customer_id(self):
        return str(self.customer.pk)


class CreateOrderTests(_AssistCase):
    def test_free_form_line_makes_an_order_with_totals(self):
        order = run(
            orders_core.create_order(self.client, customer=self.customer_id, line_items=[FREIGHT])
        )
        self.assertTrue(order["order_number"])
        self.assertEqual(order["grand_total"], "3300.00")
        self.assertEqual(order["company"], str(self.company.pk))
        (line,) = order["line_items"]
        self.assertEqual(line["sku"], orders_core.FREE_FORM_SKU)
        self.assertIsNone(line["variant"])
        self.assertEqual(Decimal(line["quantity"]), Decimal("1"))
        self.assertEqual(line["line_total_ex_tax"], "3300.00")

    def test_variant_line_defaults_name_sku_and_price_from_the_catalog(self):
        order = run(
            orders_core.create_order(
                self.client, customer=self.customer_id,
                line_items=[{"variant": str(self.variant.pk), "quantity": 4}],
            )
        )
        (line,) = order["line_items"]
        self.assertEqual((line["item_name"], line["sku"]), ("Widget A", "W-1-A"))
        self.assertEqual(Decimal(line["unit_price_ex_tax"]), Decimal("25.00"))
        self.assertEqual(order["grand_total"], "100.00")

    def test_a_bad_line_creates_nothing(self):
        for bad in (
            {"item_name": "No price"},
            {"unit_price_ex_tax": "5.00"},
            {**FREIGHT, "line_total_ex_tax": "1.00"},
        ):
            with self.subTest(line=bad), self.assertRaises(ERPValidationError):
                run(
                    orders_core.create_order(
                        self.client, customer=self.customer_id, line_items=[FREIGHT, bad]
                    )
                )
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderLineItem.objects.count(), 0)

    def test_idempotency_key_replays_the_order_without_doubling_lines(self):
        kwargs = dict(customer=self.customer_id, line_items=[FREIGHT], idempotency_key="blu-1")
        first = run(orders_core.create_order(self.client, **kwargs))
        again = run(orders_core.create_order(self.client, **kwargs))
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderLineItem.objects.count(), 1)
        self.assertEqual(again["grand_total"], "3300.00")

    def test_add_and_delete_a_line_recalculates(self):
        order = run(
            orders_core.create_order(self.client, customer=self.customer_id, line_items=[FREIGHT])
        )
        order = run(
            orders_core.create_order_line(
                self.client, order["id"], {"variant": str(self.variant.pk), "quantity": 2}
            )
        )
        self.assertEqual(order["grand_total"], "3350.00")
        widget = next(li for li in order["line_items"] if li["sku"] == "W-1-A")
        order = run(orders_core.delete_order_line(self.client, widget["id"]))
        self.assertEqual(order["grand_total"], "3300.00")
        self.assertEqual(len(order["line_items"]), 1)


class CreateInvoiceTests(_AssistCase):
    def test_create_invoice_makes_the_order_and_a_draft_invoice(self):
        result = run(
            orders_core.create_invoice(
                self.client, customer=self.customer_id, line_items=[FREIGHT],
                payment_terms="due_on_receipt", notes="Freight for the March shipment",
            )
        )
        invoice, order = result["invoice"], result["order"]
        self.assertEqual(invoice["status"], SalesInvoice.Status.DRAFT)
        self.assertEqual(invoice["grand_total"], "3300.00")
        self.assertEqual(invoice["order"], order["id"])
        self.assertEqual(invoice["notes"], "Freight for the March shipment")
        self.assertTrue(invoice["invoice_number"])
        self.assertEqual(SalesInvoice.objects.count(), 1)

    def test_replay_returns_the_same_pair(self):
        kwargs = dict(customer=self.customer_id, line_items=[FREIGHT], idempotency_key="inv-1")
        first = run(orders_core.create_invoice(self.client, **kwargs))
        again = run(orders_core.create_invoice(self.client, **kwargs))
        self.assertEqual(again["invoice"]["id"], first["invoice"]["id"])
        self.assertEqual((Order.objects.count(), SalesInvoice.objects.count()), (1, 1))

    def test_no_lines_is_refused_before_anything_is_written(self):
        with self.assertRaises(ERPValidationError):
            run(orders_core.create_invoice(self.client, customer=self.customer_id, line_items=[]))
        self.assertEqual(Order.objects.count(), 0)

    def test_list_get_and_update(self):
        made = run(
            orders_core.create_invoice(self.client, customer=self.customer_id, line_items=[FREIGHT])
        )["invoice"]
        listed = run(orders_core.list_invoices(self.client, status="draft"))
        self.assertEqual([i["id"] for i in listed], [made["id"]])
        self.assertEqual(run(orders_core.get_invoice(self.client, made["id"]))["id"], made["id"])
        updated = run(
            orders_core.update_invoice(
                self.client, made["id"], {"due_date": "2031-01-31", "internal_notes": "checked"}
            )
        )
        self.assertEqual(updated["due_date"], "2031-01-31")
        self.assertEqual(updated["internal_notes"], "checked")

    def test_amounts_are_not_writable(self):
        made = run(
            orders_core.create_invoice(self.client, customer=self.customer_id, line_items=[FREIGHT])
        )["invoice"]
        with self.assertRaises(ERPValidationError):
            run(orders_core.update_invoice(self.client, made["id"], {"grand_total": "1.00"}))
        self.assertEqual(SalesInvoice.objects.get().grand_total, Decimal("3300.00"))


class QuoteTests(_AssistCase):
    def test_free_form_quote_line_then_convert_to_order(self):
        quote = run(
            orders_core.create_quote(
                self.client, customer=self.customer_id,
                line_items=[{"item_name": "Site survey", "unit_price_ex_tax": "450.00", "notes": "half day"}],
            )
        )
        self.assertEqual(quote["grand_total"], "450.00")
        self.assertEqual(QuoteLineItem.objects.get().line_notes, "half day")
        order = run(orders_core.convert_quote_to_order(self.client, quote["id"]))
        self.assertTrue(order["created"])
        self.assertEqual(order["quote"], quote["id"])
        self.assertEqual([li["item_name"] for li in order["line_items"]], ["Site survey"])
        again = run(orders_core.convert_quote_to_order(self.client, quote["id"]))
        self.assertFalse(again["created"])
        self.assertEqual(again["id"], order["id"])
        self.assertEqual(Order.objects.count(), 1)

    def test_a_bad_quote_line_leaves_no_quote(self):
        with self.assertRaises(ERPValidationError):
            run(
                orders_core.create_quote(
                    self.client, customer=self.customer_id, line_items=[{"item_name": "No price"}]
                )
            )
        self.assertEqual(Quote.objects.count(), 0)

    def test_add_and_delete_a_quote_line(self):
        quote = run(orders_core.create_quote(self.client, customer=self.customer_id))
        quote = run(
            orders_core.create_quote_line(
                self.client, quote["id"], {"variant": str(self.variant.pk), "quantity": 3}
            )
        )
        self.assertEqual(quote["grand_total"], "75.00")
        quote = run(orders_core.delete_quote_line(self.client, quote["line_items"][0]["id"]))
        self.assertEqual(quote["grand_total"], "0.00")
        self.assertEqual(quote["line_items"], [])


class PurchaseOrderTests(_AssistCase):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(
            company_name="Acme Corp", supplier_code="ACME-CR", company=self.company,
        )

    def _line(self, **extra):
        return {"variant": str(self.variant.pk), "quantity_ordered": 10, "unit_cost": "12.50", **extra}

    def test_create_purchase_order_numbers_itself_and_totals(self):
        po = run(
            purchasing_core.create_purchase_order(
                self.client, supplier=str(self.supplier.pk), line_items=[self._line()],
            )
        )
        self.assertRegex(po["po_number"], r"^PO-\d+$")
        self.assertEqual(po["status"], PurchaseOrder.Status.DRAFT)
        self.assertEqual(po["company"], str(self.company.pk))
        self.assertEqual(po["grand_total"], "125.00")
        (line,) = po["line_items"]
        self.assertEqual((line["item_name"], line["our_sku"]), ("Widget A", "W-1-A"))

    def test_quantity_is_accepted_as_an_alias(self):
        line = {"variant": str(self.variant.pk), "quantity": 2, "unit_cost": "1.00"}
        po = run(
            purchasing_core.create_purchase_order(
                self.client, supplier=str(self.supplier.pk), line_items=[line],
            )
        )
        self.assertEqual(Decimal(po["line_items"][0]["quantity_ordered"]), Decimal("2"))

    def test_a_line_without_a_variant_creates_nothing(self):
        with self.assertRaises(ERPValidationError) as caught:
            run(
                purchasing_core.create_purchase_order(
                    self.client, supplier=str(self.supplier.pk),
                    line_items=[{"item_name": "Freight", "quantity_ordered": 1, "unit_cost": "5"}],
                )
            )
        self.assertIn("variant", str(caught.exception))
        self.assertEqual(PurchaseOrder.objects.count(), 0)

    def test_add_and_delete_a_po_line(self):
        po = run(purchasing_core.create_purchase_order(self.client, supplier=str(self.supplier.pk)))
        po = run(purchasing_core.create_po_line(self.client, po["id"], self._line()))
        self.assertEqual(po["grand_total"], "125.00")
        po = run(purchasing_core.delete_po_line(self.client, po["line_items"][0]["id"]))
        self.assertEqual(po["grand_total"], "0.00")
        self.assertEqual(POLineItem.objects.count(), 0)


class PartyContactTests(_AssistCase):
    def test_billing_email_and_a_titled_relationship(self):
        person = self.customer.party
        org = Party.objects.create(
            company=self.company, kind=Party.Kind.ORGANISATION, display_name="Example Aerospace",
        )
        email = run(
            parties_core.add_party_email(
                self.client, str(org.pk), email="invoices@example.com", purpose="billing"
            )
        )
        self.assertEqual(email["purpose"], "billing")
        self.assertTrue(PartyEmail.objects.filter(party=org, purpose="billing").exists())
        rel = run(
            parties_core.create_party_relationship(
                self.client, from_party=str(person.pk), to_party=str(org.pk),
                kind="employment", title="CEO",
            )
        )
        self.assertEqual(rel["title"], "CEO")
        self.assertEqual(PartyRelationship.objects.get(pk=rel["id"]).kind, "employment")
        listed = run(parties_core.list_party_relationships(self.client, str(org.pk)))
        self.assertEqual([r["id"] for r in listed], [rel["id"]])

    def test_add_phone(self):
        phone = run(
            parties_core.add_party_phone(
                self.client, str(self.customer.party.pk), number="+12025550143", purpose="work"
            )
        )
        self.assertEqual(phone["number_e164"], "+12025550143")


class AdapterToolTests(_AssistCase):
    NEW_TOOLS = (
        "create_order", "create_order_line", "delete_order_line", "create_invoice",
        "list_invoices", "get_invoice", "update_invoice", "convert_quote_to_order",
        "create_quote_line", "delete_quote_line", "create_purchase_order", "create_po_line",
        "delete_po_line", "add_party_email", "add_party_phone", "list_party_relationships",
        "create_party_relationship",
    )

    def test_every_new_tool_is_registered(self):
        registered = {tool.name for tool in run(mcp_adapter.mcp.list_tools())}
        self.assertEqual(sorted(set(self.NEW_TOOLS) - registered), [])

    def test_line_deletes_refuse_without_confirm(self):
        for tool in (
            mcp_adapter.delete_order_line, mcp_adapter.delete_quote_line, mcp_adapter.delete_po_line,
        ):
            with self.subTest(tool=tool.__name__):
                self.assertEqual(run(tool("x"))["error"], "ConfirmationRequired")

    def test_a_refused_create_comes_back_as_an_error_envelope(self):
        async def call():
            mcp_adapter._shared_client = self.client
            try:
                return await mcp_adapter.create_invoice(customer=self.customer_id, line_items=[])
            finally:
                mcp_adapter._shared_client = None

        result = run(call())
        self.assertEqual(result["error"], "ERPValidationError")
        self.assertEqual(Order.objects.count(), 0)


class PaymentToolTests(_AssistCase):
    """record_invoice_payment / refund_payment / list_payments / get_payment."""

    def setUp(self):
        super().setUp()
        from accounting.tests.test_posting import make_posting_rules

        make_posting_rules(self.company)
        self.order = Order.objects.create(
            customer=self.customer, company=self.company, order_number="SO-PAYTOOL",
            subtotal_ex_tax=Decimal("100"), grand_total=Decimal("100"), balance_due=Decimal("100"),
        )
        self.invoice = SalesInvoice.objects.create(
            order=self.order, company=self.company, subtotal_ex_tax=Decimal("100"),
            grand_total=Decimal("100"), balance_due=Decimal("100"),
        )
        self.args = dict(
            invoice_id=str(self.invoice.pk), amount="100.00", payment_date="2026-08-27",
            payment_method="check", reference="CHK-1042",
        )

    def test_a_check_is_recorded_once_however_often_the_call_repeats(self):
        from payments.models import Payment

        first = run(orders_core.record_invoice_payment(self.client, **self.args))
        self.assertTrue(first["created"])
        self.assertEqual(first["invoice"]["status"], "paid")
        self.assertEqual(first["invoice"]["paid_date"], "2026-08-27")
        self.assertEqual(first["payment"]["payment_method"], "check")
        again = run(orders_core.record_invoice_payment(self.client, **self.args))
        self.assertFalse(again["created"])
        self.assertEqual(again["payment"]["id"], first["payment"]["id"])
        self.assertEqual(Payment.objects.count(), 1)

        listed = run(orders_core.list_payments(self.client, order=str(self.order.pk)))
        self.assertEqual([p["id"] for p in listed], [first["payment"]["id"]])
        fetched = run(orders_core.get_payment(self.client, first["payment"]["id"]))
        self.assertEqual(fetched["transaction_id"], "CHK-1042")

    def test_two_partial_payments_with_different_references_both_land(self):
        from payments.models import Payment

        args = {**self.args, "amount": 40}
        run(orders_core.record_invoice_payment(self.client, **args))
        run(orders_core.record_invoice_payment(self.client, **{**args, "reference": "CHK-1043"}))
        self.assertEqual(Payment.objects.count(), 2)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.balance_due, Decimal("20.00"))

    def test_bad_amounts_never_reach_the_api(self):
        from payments.models import Payment

        for amount in ("0", "-5", "ten", "10.001", None, float("nan")):
            with self.subTest(amount=amount), self.assertRaises(ERPValidationError):
                run(orders_core.record_invoice_payment(self.client, **{**self.args, "amount": amount}))
        self.assertEqual(Payment.objects.count(), 0)

    def test_an_overpayment_comes_back_as_the_reason(self):
        with self.assertRaises(ERPValidationError) as ctx:
            run(orders_core.record_invoice_payment(self.client, **{**self.args, "amount": "100.01"}))
        self.assertIn("balance due", str(ctx.exception))

    def test_the_tools_refuse_without_confirm(self):
        from payments.models import Payment

        result = run(mcp_adapter.record_invoice_payment(**self.args))
        self.assertEqual(result["error"], "ConfirmationRequired")
        result = run(mcp_adapter.refund_payment(payment_id="x", amount="1", reason="y"))
        self.assertEqual(result["error"], "ConfirmationRequired")
        self.assertEqual(Payment.objects.count(), 0)

    def test_a_refund_is_recorded_once(self):
        from payments.models import Payment

        paid = run(orders_core.record_invoice_payment(self.client, **self.args))
        payment_id = paid["payment"]["id"]
        refund = run(orders_core.refund_payment(self.client, payment_id, amount="30", reason="Overbilled"))
        self.assertTrue(refund["created"])
        self.assertEqual(refund["refund"]["amount"], "30.00")
        again = run(orders_core.refund_payment(self.client, payment_id, amount="30", reason="Overbilled"))
        self.assertFalse(again["created"])
        self.assertEqual(Payment.objects.filter(payment_type="refund").count(), 1)
        with self.assertRaises(ERPValidationError):
            run(orders_core.refund_payment(self.client, payment_id, amount="30", reason="  "))


class SendDocumentEmailToolTests(_AssistCase):
    """send_invoice_email / send_quote_email."""

    def setUp(self):
        super().setUp()
        from accounting.tests.test_posting import make_posting_rules

        make_posting_rules(self.company)
        self.order = Order.objects.create(
            customer=self.customer, company=self.company, order_number="SO-MAILTOOL",
            subtotal_ex_tax=Decimal("100"), grand_total=Decimal("100"), balance_due=Decimal("100"),
        )
        self.invoice = SalesInvoice.objects.create(
            order=self.order, company=self.company, subtotal_ex_tax=Decimal("100"),
            grand_total=Decimal("100"), balance_due=Decimal("100"),
        )

    def test_nothing_is_sent_without_confirm(self):
        from django.core import mail

        for tool, key in ((mcp_adapter.send_invoice_email, "invoice_id"),
                          (mcp_adapter.send_quote_email, "quote_id")):
            result = run(tool(**{key: str(self.invoice.pk)}))
            self.assertEqual(result["error"], "ConfirmationRequired")
        self.assertEqual(len(mail.outbox), 0)

    def test_an_invoice_goes_out_once(self):
        from django.core import mail

        sent = run(orders_core.send_invoice_email(self.client, str(self.invoice.pk), message="  Thank you.  "))
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(sent["recipient"], self.customer.email)
        self.assertIn("Thank you.", mail.outbox[0].body)
        again = run(orders_core.send_invoice_email(self.client, str(self.invoice.pk)))
        self.assertEqual(again["status"], "already_sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_an_address_not_on_file_comes_back_with_the_ones_that_are(self):
        from django.core import mail

        with self.assertRaises(ERPValidationError) as ctx:
            run(orders_core.send_invoice_email(
                self.client, str(self.invoice.pk), recipient_email="attacker@elsewhere.test",
            ))
        self.assertIn("recipient_not_on_file", str(ctx.exception))
        self.assertEqual(len(mail.outbox), 0)


class ReceivePurchaseOrderToolTests(_AssistCase):
    """receive_purchase_order: the guarded receiving service, not a bare receipt row."""

    def setUp(self):
        super().setUp()
        from accounting.tests.test_posting import make_posting_rules
        from inventory.models import Warehouse

        make_posting_rules(self.company)
        supplier = Supplier.objects.create(
            company_name="Northwind Fasteners", supplier_code="SUP-RCV", company=self.company, is_active=True,
        )
        Warehouse.objects.create(
            warehouse_code="WH-RCV", name="East", company=self.company, default_for_company=self.company,
        )
        self.po = PurchaseOrder.objects.create(
            company=self.company, supplier=supplier, status=PurchaseOrder.Status.SENT,
        )
        self.line = POLineItem.objects.create(
            purchase_order=self.po, variant=self.variant, item_name="Widget A", our_sku="W-1-A",
            quantity_ordered=Decimal("10"), unit_cost=Decimal("9"),
        )
        self.args = dict(lines=[{"po_line_item": str(self.line.pk), "quantity_received": 4}],
                         tracking_number="1Z-FIRST", confirm=True)

    def on_hand(self):
        from inventory.models import WarehouseStock

        return sum((s.quantity for s in WarehouseStock.objects.filter(variant=self.variant)), Decimal("0"))

    def test_a_delivery_reaches_stock_once_however_often_the_call_repeats(self):
        from purchasing.models import POReceipt

        result = run(purchasing_core.receive_purchase_order(self.client, str(self.po.pk), **self.args))
        receipt = result["receipt"]
        self.assertTrue(result["written"])
        self.assertEqual(receipt["status"], "posted")
        self.assertEqual(len(receipt["lines"]), 1)
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity_received, Decimal("4"))
        self.assertEqual(self.on_hand(), Decimal("4"))
        # The same delivery said another way ("4.0", upper-case id) is the same attempt.
        retry = dict(self.args, lines=[{"po_line_item": str(self.line.pk).upper(), "quantity_received": "4.0"}])
        for args in (self.args, retry):
            again = run(purchasing_core.receive_purchase_order(self.client, str(self.po.pk), **args))
            self.assertEqual((again["written"], again["already_recorded"]), (False, True))
            self.assertEqual(again["receipt"]["id"], receipt["id"])
        self.assertEqual((POReceipt.objects.count(), self.on_hand()), (1, Decimal("4")))
        # The rest, on its own tracking number, is a second delivery.
        run(purchasing_core.receive_purchase_order(
            self.client, str(self.po.pk),
            lines=[{"po_line_item": str(self.line.pk), "quantity_received": "6"}],
            tracking_number="1Z-SECOND", close_when_complete=True, confirm=True,
        ))
        self.po.refresh_from_db()
        self.assertEqual((POReceipt.objects.count(), self.on_hand()), (2, Decimal("10")))
        self.assertEqual(self.po.status, PurchaseOrder.Status.CLOSED)

    def test_refusals_move_no_stock(self):
        bad = [
            [],
            [{"quantity_received": 1}],
            [{"po_line_item": str(self.line.pk), "quantity_received": 0}],
            [{"po_line_item": str(self.line.pk), "quantity_received": "lots"}],
            [{"po_line_item": str(self.line.pk), "quantity_received": 1}] * 2,
            [{"po_line_item": str(self.line.pk), "quantity_received": "1e30"}],
            [{"po_line_item": str(self.line.pk), "quantity_received": "0.0001"}],
            [{"po_line_item": str(self.line.pk), "quantity_received": 11}],  # more than ordered
        ]
        for lines in bad:
            with self.subTest(lines=lines), self.assertRaises(ERPValidationError):
                run(purchasing_core.receive_purchase_order(
                    self.client, str(self.po.pk), lines=lines, confirm=True))
        with self.assertRaises(ERPValidationError):
            run(purchasing_core.receive_purchase_order(
                self.client, str(self.po.pk), warehouse="nope", confirm=True,
                lines=[{"po_line_item": str(self.line.pk), "quantity_received": 1}]))
        PurchaseOrder.objects.filter(pk=self.po.pk).update(status=PurchaseOrder.Status.DRAFT)
        with self.assertRaises(ERPValidationError) as ctx:
            run(purchasing_core.receive_purchase_order(self.client, str(self.po.pk), **self.args))
        self.assertIn("not been sent", str(ctx.exception))
        self.assertEqual(self.on_hand(), Decimal("0"))

    def test_without_confirm_the_preview_shows_what_would_be_received(self):
        result = run(purchasing_core.receive_purchase_order(
            self.client, str(self.po.pk), lines=self.args["lines"]))
        self.assertEqual((result["error"], result["written"]), ("ConfirmationRequired", False))
        preview = result["preview"]
        self.assertEqual((preview["po_number"], preview["status"]), (self.po.po_number, "sent"))
        self.assertEqual(preview["lines"][0]["sku"], "W-1-A")
        self.assertEqual(Decimal(preview["lines"][0]["receiving_now"]), Decimal("4"))
        self.assertEqual(self.on_hand(), Decimal("0"))
