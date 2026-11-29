"""Reconcile endpoint tests.

POST /api/v1/orders/sales-invoices/by-token/<uuid>/reconcile/ is called by
the Qwik Stripe webhook. Guards the reconciliation invariants:

- partial payment -> PARTIAL with amount_paid/balance_due accumulated from
  the captured payment ledger (never a single event's amount)
- a second payment completing the total -> PAID (+paid_date, order advances)
- duplicate webhook (same transaction_id) -> single Payment row, totals
  unchanged
- late "processing"/"failed" after PAID -> no downgrade

- two "processing" deliveries racing each other -> single Payment row, no
  IntegrityError (the loser reads the winner's row)

The test database is built from the models, so the partial unique constraint
uniq_payment_txn exists here and really rejects a second row.
SalesInvoiceReconcileRacePostgresTests runs that race with two real
transactions, on Postgres only (CI job "Test Suite (Postgres 17)").
"""

from __future__ import annotations

import re
import threading
import time
from datetime import date
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections, transaction
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from accounting.tests.test_posting import make_posting_rules
from core.models import Company
from core.tests.helpers import make_staff_user
from customers.models import Customer
from orders.models import Order, SalesInvoice
from orders.views import sales_invoice_reconcile
from payments.models import Payment


class SalesInvoiceReconcileTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Example Supply, Inc")
        make_posting_rules(self.company)
        self.customer = Customer.objects.create(
            first_name="Web",
            last_name="Hook",
            email="hook@example.com",
            company=self.company,
        )
        self.order = Order.objects.create(
            customer=self.customer,
            company=self.company,
            status=Order.Status.AWAITING_PAYMENT,
            payment_status=Order.PaymentStatus.UNPAID,
            grand_total=Decimal("1000.00"),
            balance_due=Decimal("1000.00"),
        )
        self.invoice = SalesInvoice.objects.create(
            order=self.order,
            company=self.company,
            status=SalesInvoice.Status.SENT,
            grand_total=Decimal("1000.00"),
            balance_due=Decimal("1000.00"),
        )
        self.user = make_staff_user(username="worker", password="pw")
        self.factory = APIRequestFactory()

    def _reconcile(self, *, event="paid", amount_cents=0, fee_cents=0, pi="pi_test_1", method="card"):
        request = self.factory.post(
            f"/api/v1/orders/sales-invoices/by-token/{self.invoice.payment_token}/reconcile/",
            {
                "event": event,
                "amount_cents": amount_cents,
                "convenience_fee_cents": fee_cents,
                "stripe_payment_intent_id": pi,
                "method": method,
            },
            format="json",
        )
        force_authenticate(request, user=self.user)
        return sales_invoice_reconcile(request, token=self.invoice.payment_token)

    def _refresh(self):
        self.invoice.refresh_from_db()
        self.order.refresh_from_db()

    def test_partial_payment_marks_partial_with_accumulated_amounts(self):
        # $412.00 gross, $12.00 convenience fee -> $400.00 applied to invoice
        response = self._reconcile(amount_cents=41200, fee_cents=1200, pi="pi_partial")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], SalesInvoice.Status.PARTIAL)

        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PARTIAL)
        self.assertEqual(self.invoice.amount_paid, Decimal("400.00"))
        self.assertEqual(self.invoice.balance_due, Decimal("600.00"))
        self.assertIsNone(self.invoice.paid_date)

        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PARTIAL)
        self.assertEqual(self.order.amount_paid, Decimal("400.00"))
        self.assertEqual(self.order.balance_due, Decimal("600.00"))
        # Not fully paid — order must not advance out of AWAITING_PAYMENT.
        self.assertEqual(self.order.status, Order.Status.AWAITING_PAYMENT)
        self.assertEqual(self.order.stripe_payment_intent_id, "pi_partial")

        payment = Payment.objects.get(transaction_id="pi_partial")
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.amount, Decimal("412.00"))
        self.assertEqual(payment.convenience_fee, Decimal("12.00"))
        self.assertRegex(payment.payment_number, re.compile(r"^PAY-\d{5}$"))

    def test_second_payment_completes_the_total(self):
        self._reconcile(amount_cents=41200, fee_cents=1200, pi="pi_first")
        # $618.00 gross, $18.00 fee -> $600.00 applied; 400 + 600 = 1000
        response = self._reconcile(amount_cents=61800, fee_cents=1800, pi="pi_second")
        self.assertEqual(response.data["status"], SalesInvoice.Status.PAID)

        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PAID)
        self.assertEqual(self.invoice.amount_paid, Decimal("1000.00"))
        self.assertEqual(self.invoice.balance_due, Decimal("0.00"))
        self.assertEqual(self.invoice.paid_date, date.today())

        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(self.order.amount_paid, Decimal("1000.00"))
        self.assertEqual(self.order.balance_due, Decimal("0.00"))
        self.assertEqual(self.order.status, Order.Status.AWAITING_FULFILLMENT)

        self.assertEqual(Payment.objects.count(), 2)

    def test_duplicate_webhook_is_idempotent(self):
        self._reconcile(amount_cents=103000, fee_cents=3000, pi="pi_full")
        self._refresh()
        first_paid_date = self.invoice.paid_date

        response = self._reconcile(amount_cents=103000, fee_cents=3000, pi="pi_full")
        self.assertEqual(response.status_code, 200)

        self._refresh()
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PAID)
        self.assertEqual(self.invoice.amount_paid, Decimal("1000.00"))
        self.assertEqual(self.invoice.balance_due, Decimal("0.00"))
        self.assertEqual(self.invoice.paid_date, first_paid_date)
        self.assertEqual(self.order.amount_paid, Decimal("1000.00"))
        self.assertEqual(self.order.balance_due, Decimal("0.00"))

    def test_duplicate_partial_webhook_does_not_double_count(self):
        self._reconcile(amount_cents=41200, fee_cents=1200, pi="pi_partial")
        self._reconcile(amount_cents=41200, fee_cents=1200, pi="pi_partial")

        self._refresh()
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PARTIAL)
        self.assertEqual(self.invoice.amount_paid, Decimal("400.00"))
        self.assertEqual(self.invoice.balance_due, Decimal("600.00"))
        self.assertEqual(self.order.amount_paid, Decimal("400.00"))
        self.assertEqual(self.order.balance_due, Decimal("600.00"))

    def test_late_processing_event_does_not_downgrade_paid(self):
        self._reconcile(amount_cents=100000, fee_cents=0, pi="pi_ach", method="ach")
        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PAID)

        response = self._reconcile(event="processing", amount_cents=100000, pi="pi_ach", method="ach")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], SalesInvoice.Status.PAID)

        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PAID)
        self.assertEqual(self.invoice.amount_paid, Decimal("1000.00"))
        self.assertEqual(self.invoice.paid_date, date.today())
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(Payment.objects.count(), 1)

    def test_late_failed_event_does_not_downgrade_paid(self):
        self._reconcile(amount_cents=103000, fee_cents=3000, pi="pi_full")
        response = self._reconcile(event="failed", amount_cents=103000, pi="pi_full")
        self.assertEqual(response.data["status"], SalesInvoice.Status.PAID)

        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PAID)

    def test_processing_then_paid_promotes_the_same_payment_row(self):
        self._reconcile(event="processing", amount_cents=100000, pi="pi_ach", method="ach")
        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PROCESSING)
        payment = Payment.objects.get(transaction_id="pi_ach")
        self.assertEqual(payment.status, Payment.Status.PENDING)

        self._reconcile(amount_cents=100000, fee_cents=0, pi="pi_ach", method="ach")
        self._refresh()
        self.assertEqual(Payment.objects.count(), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertIsNotNone(payment.payment_date)
        self.assertIsNotNone(payment.settled_date)
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PAID)
        self.assertEqual(self.invoice.amount_paid, Decimal("1000.00"))
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)

    def test_duplicate_processing_event_keeps_one_payment_row(self):
        self._reconcile(event="processing", amount_cents=100000, pi="pi_ach", method="ach")
        response = self._reconcile(event="processing", amount_cents=100000, pi="pi_ach", method="ach")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], SalesInvoice.Status.PROCESSING)
        self.assertEqual(Payment.objects.filter(transaction_id="pi_ach").count(), 1)

    def test_processing_race_reads_the_winners_row_instead_of_500(self):
        """Two "processing" deliveries for one PaymentIntent, both past the
        existence check before either inserted. The loser's INSERT is refused
        by uniq_payment_txn; it must read the winner's row and still update
        the invoice and the order, not raise IntegrityError.

        Reproduced in one thread: the winner's row is stored, and the loser's
        first lookup is made to miss it (as it does when the winner has not
        committed yet), so the loser goes on to INSERT.
        """
        winner = Payment.objects.create(
            order=self.order,
            invoice=self.invoice,
            company=self.company,
            payment_method=Payment.PaymentMethod.ACH,
            payment_provider=Payment.PaymentProvider.STRIPE,
            transaction_id="pi_ach",
            amount=Decimal("1000.00"),
            net_amount=Decimal("1000.00"),
            status=Payment.Status.PENDING,
        )
        real_get = QuerySet.get
        missed = []

        def get_missing_the_winner_once(queryset, *args, **kwargs):
            if queryset.model is Payment and not missed:
                missed.append(kwargs)
                raise Payment.DoesNotExist
            return real_get(queryset, *args, **kwargs)

        with patch.object(QuerySet, "get", get_missing_the_winner_once):
            response = self._reconcile(
                event="processing", amount_cents=100000, pi="pi_ach", method="ach"
            )

        self.assertEqual(len(missed), 1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], SalesInvoice.Status.PROCESSING)
        self.assertEqual(list(Payment.objects.filter(transaction_id="pi_ach")), [winner])
        self._refresh()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PROCESSING)
        self.assertEqual(self.order.stripe_payment_intent_id, "pi_ach")


@skipUnless(connection.vendor == "postgresql", "needs row-level lock waits (Postgres)")
class SalesInvoiceReconcileRacePostgresTests(TransactionTestCase):
    """Two "processing" deliveries for one PaymentIntent, as two transactions.

    The first has inserted its Payment and not committed when the second
    arrives. The second cannot see that row, so it goes on to insert its own:
    it waits behind the first (on the payment-number sequence the first holds,
    or on its uniq_payment_txn entry) and is refused by uniq_payment_txn once
    the first commits. Before the fix that IntegrityError left the view as a
    500."""

    def setUp(self):
        self.company = Company.objects.create(name="Example Supply, Inc")
        make_posting_rules(self.company)
        self.customer = Customer.objects.create(
            first_name="Web", last_name="Hook", email="hook@example.com",
            company=self.company,
        )
        self.order = Order.objects.create(
            customer=self.customer,
            company=self.company,
            status=Order.Status.AWAITING_PAYMENT,
            payment_status=Order.PaymentStatus.UNPAID,
            grand_total=Decimal("1000.00"),
            balance_due=Decimal("1000.00"),
        )
        self.invoice = SalesInvoice.objects.create(
            order=self.order,
            company=self.company,
            status=SalesInvoice.Status.SENT,
            grand_total=Decimal("1000.00"),
            balance_due=Decimal("1000.00"),
        )
        self.user = make_staff_user(username="worker", password="pw")

    def test_second_processing_delivery_waits_then_reads_the_first_ones_row(self):
        result = {}

        def second_delivery():
            try:
                request = APIRequestFactory().post(
                    f"/api/v1/orders/sales-invoices/by-token/{self.invoice.payment_token}/reconcile/",
                    {
                        "event": "processing",
                        "amount_cents": 100000,
                        "convenience_fee_cents": 0,
                        "stripe_payment_intent_id": "pi_ach",
                        "method": "ach",
                    },
                    format="json",
                )
                force_authenticate(request, user=self.user)
                result["response"] = sales_invoice_reconcile(
                    request, token=self.invoice.payment_token
                )
            except Exception as exc:  # noqa: BLE001 - reported by the assertions below
                result["error"] = exc
            finally:
                connections.close_all()

        thread = threading.Thread(target=second_delivery)
        with transaction.atomic():
            first = Payment.objects.create(
                order=self.order,
                invoice=self.invoice,
                company=self.company,
                payment_method=Payment.PaymentMethod.ACH,
                payment_provider=Payment.PaymentProvider.STRIPE,
                transaction_id="pi_ach",
                amount=Decimal("1000.00"),
                net_amount=Decimal("1000.00"),
                status=Payment.Status.PENDING,
            )
            thread.start()
            # Commit only once the second delivery is really waiting on our row.
            deadline = time.monotonic() + 90
            waiting = []
            while not waiting and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pid, left(query, 80) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                    waiting = cursor.fetchall()
            self.assertEqual(len(waiting), 1, f"the second delivery never waited on our row: {result}")
        thread.join(timeout=90)
        self.assertFalse(thread.is_alive())

        self.assertNotIn("error", result)
        self.assertEqual(result["response"].status_code, 200)
        self.assertEqual(result["response"].data["status"], SalesInvoice.Status.PROCESSING)
        self.assertEqual(list(Payment.objects.filter(transaction_id="pi_ach")), [first])
        self.invoice.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.PROCESSING)
        self.assertEqual(self.order.stripe_payment_intent_id, "pi_ach")
