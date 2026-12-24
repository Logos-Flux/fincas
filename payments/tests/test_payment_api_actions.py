"""Recording a payment and a refund through the API.

``POST /api/v1/orders/sales-invoices/<id>/record-payment/`` and
``POST /api/v1/payments/payments/<id>/refund/`` are the API side of the
invoice page's "Record payment" and "Refund". Until these existed the only
way to book a check was the screen, so the assistant's tools told people to
go and click.

Both go through ``payments.services`` (``record_payment``,
``refund_payment``): one path for the screen and the API.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.models import FiscalPeriod, JournalEntry
from accounting.tests.test_posting import make_posting_rules
from core.service_accounts import ensure_service_account, issue_api_key
from orders.models import Order, SalesInvoice
from payments.services import record_payment
from payments.tests.test_record_payment import RecordPaymentBase

from ..models import Payment

ROLES = [
    {"name": "cashier", "label": "Cashier", "kind": "service",
     "permissions": ["orders.view_salesinvoice", "payments.view_payment",
                     "payments.record_payment", "payments.refund_payment"]},
    # May edit invoices and create Payment rows, but holds neither of the two
    # permissions made for booking money by hand.
    {"name": "invoice-clerk", "label": "Invoice clerk", "kind": "service",
     "permissions": ["orders.change_salesinvoice", "orders.view_salesinvoice",
                     "payments.add_payment", "payments.change_payment",
                     "payments.view_payment"]},
]


class _ApiBase(RecordPaymentBase):
    def setUp(self):
        super().setUp()
        make_posting_rules(self.company)
        self.api = APIClient()
        self.api.force_authenticate(user=self.user)
        self.url = f"/api/v1/orders/sales-invoices/{self.invoice.pk}/record-payment/"
        self.arrived = timezone.localdate() - timedelta(days=40)

    def post(self, **body):
        body.setdefault("amount", "100.00")
        body.setdefault("payment_date", self.arrived.isoformat())
        return self.api.post(self.url, body, format="json")


class RecordPaymentApiTests(_ApiBase):
    def test_a_check_pays_the_invoice_on_the_day_it_arrived(self):
        response = self.post(reference="CHK-1042", notes="Deposited at the branch")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body["created"])
        self.assertEqual(body["invoice"]["status"], "paid")
        self.assertEqual(body["invoice"]["balance_due"], "0.00")
        # The day the money arrived, not the day it was typed in.
        self.assertEqual(body["invoice"]["paid_date"], self.arrived.isoformat())
        payment = Payment.objects.get()
        self.assertEqual(body["payment"]["id"], str(payment.pk))
        self.assertEqual(payment.payment_method, Payment.PaymentMethod.CHECK)
        self.assertEqual(payment.payment_provider, Payment.PaymentProvider.MANUAL)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.transaction_id, "CHK-1042")
        self.assertEqual(payment.received_by, self.user.get_username())
        self.assertEqual(timezone.localtime(payment.payment_date).date(), self.arrived)
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)
        entry = JournalEntry.objects.get(
            company=self.company, entry_source=JournalEntry.EntrySource.PAYMENT,
        )
        self.assertEqual(entry.entry_date, self.arrived)

    def test_partial_payment_then_the_rest(self):
        self.assertEqual(self.post(amount="40.00", reference="A").status_code, 201)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PARTIAL)
        self.assertIsNone(self.invoice.paid_date)
        later = self.arrived + timedelta(days=5)
        response = self.post(amount="60.00", reference="B", payment_date=later.isoformat())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["invoice"]["paid_date"], later.isoformat())

    def test_a_retry_with_the_same_key_records_once(self):
        first = self.post(amount="40.00", idempotency_key="attempt-1")
        again = self.post(amount="40.00", idempotency_key="attempt-1")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["created"])
        self.assertEqual(again.json()["payment"]["id"], first.json()["payment"]["id"])
        self.assertEqual(Payment.objects.count(), 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.balance_due, Decimal("60.00"))

    def test_the_header_names_the_attempt_too(self):
        first = self.api.post(self.url, {"amount": "40.00"}, format="json", HTTP_IDEMPOTENCY_KEY="h-1")
        again = self.api.post(self.url, {"amount": "40.00"}, format="json", HTTP_IDEMPOTENCY_KEY="h-1")
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(Payment.objects.count(), 1)

    def test_two_customers_checks_may_share_a_number(self):
        other_order = Order.objects.create(
            customer=self.customer, company=self.company, order_number="SO-OTHER",
            grand_total=Decimal("40"), balance_due=Decimal("40"),
        )
        other = SalesInvoice.objects.create(
            order=other_order, company=self.company, grand_total=Decimal("40"),
            balance_due=Decimal("40"),
        )
        self.assertEqual(self.post(reference="1042").status_code, 201)
        response = self.api.post(
            f"/api/v1/orders/sales-invoices/{other.pk}/record-payment/",
            {"amount": "40.00", "reference": "1042"}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Payment.objects.filter(transaction_id="1042").count(), 2)

    def test_no_date_means_today_here(self):
        response = self.api.post(self.url, {"amount": "100.00"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["invoice"]["paid_date"], timezone.localdate().isoformat())

    def test_a_key_whose_payment_was_refunded_is_a_conflict_not_a_replay(self):
        from payments.services import refund_payment

        first = self.post(idempotency_key="k")
        self.assertEqual(first.status_code, 201)
        refund_payment(Payment.objects.get(), Decimal("100"), reason="Bounced")
        response = self.post(idempotency_key="k")
        self.assertEqual(response.status_code, 409, response.content)

    def test_a_key_longer_than_the_column_is_refused_not_cut(self):
        response = self.api.post(
            self.url, {"amount": "40.00"}, format="json", HTTP_IDEMPOTENCY_KEY="k" * 65,
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.post(amount="40.00", idempotency_key="k" * 65).status_code, 400)
        self.assertEqual(Payment.objects.count(), 0)

    def test_a_key_that_names_another_payment_is_a_conflict(self):
        self.assertEqual(self.post(amount="40.00", idempotency_key="k").status_code, 201)
        response = self.post(amount="25.00", idempotency_key="k")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "payment_conflict")
        other_order = Order.objects.create(
            customer=self.customer, company=self.company, order_number="SO-OTHER",
            grand_total=Decimal("40"), balance_due=Decimal("40"),
        )
        other = SalesInvoice.objects.create(
            order=other_order, company=self.company, grand_total=Decimal("40"),
            balance_due=Decimal("40"),
        )
        response = self.api.post(
            f"/api/v1/orders/sales-invoices/{other.pk}/record-payment/",
            {"amount": "40.00", "idempotency_key": "k"}, format="json",
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(Payment.objects.count(), 1)

    def test_refusals_store_nothing(self):
        cases = [
            ({"amount": "100.01"}, 400, "payment_refused"),
            ({"amount": "0"}, 400, None),
            ({"amount": "-5"}, 400, None),
            ({"amount": "ten"}, 400, None),
            ({"amount": "10.001"}, 400, None),
            ({"payment_method": "barter"}, 400, None),
            ({"payment_date": (timezone.localdate() + timedelta(days=1)).isoformat()}, 400, None),
            ({"payment_date": "27/08/2026"}, 400, None),
        ]
        for body, status, code in cases:
            with self.subTest(body=body):
                response = self.post(**body)
                self.assertEqual(response.status_code, status, response.content)
                if code:
                    self.assertEqual(response.json()["code"], code)
        self.assertEqual(self.api.post(self.url, {}, format="json").status_code, 400)
        self.assertEqual(Payment.objects.count(), 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.amount_paid, Decimal("0"))

    def test_a_void_or_canceled_invoice_takes_no_payment(self):
        for status in (SalesInvoice.Status.VOID, SalesInvoice.Status.CANCELLED):
            SalesInvoice.objects.filter(pk=self.invoice.pk).update(status=status)
            response = self.post()
            self.assertEqual(response.status_code, 400, response.content)
            self.assertEqual(response.json()["code"], "payment_refused")
        self.assertEqual(Payment.objects.count(), 0)

    def test_a_closed_period_refuses_with_its_name(self):
        FiscalPeriod.objects.create(
            company=self.company, name="Closed month",
            start_date=self.arrived - timedelta(days=10), end_date=self.arrived + timedelta(days=10),
            status=FiscalPeriod.Status.CLOSED,
        )
        response = self.post()
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "period_closed")
        self.assertEqual(Payment.objects.count(), 0)

    def test_no_posting_rule_is_a_conflict_not_a_crash(self):
        from accounting.models import DocumentPostingRule

        DocumentPostingRule.objects.filter(company=self.company).delete()
        response = self.post()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "no_posting_rule")
        self.assertEqual(Payment.objects.count(), 0)

    def test_get_is_not_allowed_and_anonymous_is_refused(self):
        self.assertEqual(self.api.get(self.url).status_code, 405)
        self.assertIn(APIClient().post(self.url, {"amount": "1.00"}, format="json").status_code, (401, 403))
        self.assertEqual(Payment.objects.count(), 0)


class RefundApiTests(_ApiBase):
    def setUp(self):
        super().setUp()
        self.payment = record_payment(invoice=self.invoice, amount=Decimal("100"), payment_method="check")
        self.refund_url = f"/api/v1/payments/payments/{self.payment.pk}/refund/"

    def refund(self, **body):
        body.setdefault("amount", "30.00")
        body.setdefault("reason", "Overbilled")
        return self.api.post(self.refund_url, body, format="json")

    def test_partial_then_full_refund(self):
        response = self.refund()
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body["created"])
        self.assertEqual(body["refund"]["payment_type"], "refund")
        self.assertEqual(body["refund"]["amount"], "30.00")
        self.assertEqual(body["refund"]["parent_payment"], str(self.payment.pk))
        self.assertEqual(body["payment"]["status"], "captured")
        response = self.refund(amount="70.00", reason="Rest of it")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["payment"]["status"], "refunded")
        self.order.refresh_from_db()
        self.assertEqual(self.order.refunded_amount, Decimal("100.00"))

    def test_a_retry_with_the_same_key_refunds_once(self):
        first = self.refund(idempotency_key="r-1")
        again = self.refund(idempotency_key="r-1")
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertFalse(again.json()["created"])
        self.assertEqual(Payment.objects.filter(payment_type="refund").count(), 1)
        clash = self.refund(amount="5.00", idempotency_key="r-1")
        self.assertEqual(clash.status_code, 409, clash.content)

    def test_payments_list_filters_by_invoice(self):
        other_order = Order.objects.create(
            customer=self.customer, company=self.company, order_number="SO-OTHER",
            grand_total=Decimal("40"), balance_due=Decimal("40"),
        )
        other = SalesInvoice.objects.create(
            order=other_order, company=self.company, grand_total=Decimal("40"),
            balance_due=Decimal("40"),
        )
        record_payment(invoice=other, amount=Decimal("40"), payment_method="wire_transfer")
        rows = self.api.get(f"/api/v1/payments/payments/?invoice={self.invoice.pk}").json()["results"]
        self.assertEqual([row["id"] for row in rows], [str(self.payment.pk)])

    def test_refusals_store_nothing(self):
        over = self.refund(amount="100.01")
        self.assertEqual(over.status_code, 400, over.content)
        self.assertEqual(over.json()["code"], "refund_refused")
        self.assertEqual(self.refund(reason="").status_code, 400)
        self.assertEqual(self.refund(amount="0").status_code, 400)
        self.assertEqual(Payment.objects.filter(payment_type="refund").count(), 0)

    def test_a_refund_row_cannot_itself_be_refunded(self):
        refund_id = self.refund().json()["refund"]["id"]
        response = self.api.post(
            f"/api/v1/payments/payments/{refund_id}/refund/",
            {"amount": "1.00", "reason": "x"}, format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "refund_refused")


@override_settings(API_KEY="", GOLDEN_ROLES=ROLES)
class PaymentActionContractTests(_ApiBase):
    """Each action has its own permission; add_/change_ alone do not reach it."""

    def _service(self, name, role):
        svc = ensure_service_account(name, [role], company=self.company)
        _, raw = issue_api_key(svc, name=name)
        return APIClient(HTTP_AUTHORIZATION=f"Api-Key {raw}")

    def test_a_cashier_may_record_and_refund(self):
        api = self._service("till", "cashier")
        response = api.post(self.url, {"amount": "100.00"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        payment_id = response.json()["payment"]["id"]
        response = api.post(
            f"/api/v1/payments/payments/{payment_id}/refund/",
            {"amount": "10.00", "reason": "Goodwill"}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_without_its_own_permission_each_is_refused(self):
        payment = record_payment(invoice=self.invoice, amount=Decimal("40"), payment_method="check")
        api = self._service("clerk", "invoice-clerk")
        response = api.post(self.url, {"amount": "10.00"}, format="json")
        self.assertEqual(response.status_code, 403, response.content)
        response = api.post(
            f"/api/v1/payments/payments/{payment.pk}/refund/",
            {"amount": "10.00", "reason": "x"}, format="json",
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(Payment.objects.count(), 1)
