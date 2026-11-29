"""Two concurrent "create this Payment" calls for the same payment must not 500.

Callers derive ``payment_number`` from the gateway's payment id and may POST it
twice at once (a retry, a second webhook delivery). Both requests pass the
serializer's uniqueness check before either has committed; the loser's INSERT
then hits the database's own unique constraint (``payment_number``, or
``uniq_payment_txn`` on ``transaction_id``) as an IntegrityError.
``PaymentViewSet`` used to let that through as a 500; it now answers the loser
with the row that won (200) when that row is the same payment, and with 409
``payment_conflict`` when it is a different one.

A single-threaded test cannot have two requests in validation at once: the
second sequential call is refused by the serializer with 400, which was always
harmless. So ``PaymentCreateRaceTests`` puts the request in the state the race
produces, a row already stored and the serializer's pre-check switched off,
and lets the real database constraint reject the INSERT.
``PaymentCreateRacePostgresTests`` runs the race itself, two transactions and
nothing patched, on Postgres only (CI job "Test Suite (Postgres 17)"): SQLite
has one writer at a time and cannot hold the loser's INSERT waiting on the
winner's commit.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient
from rest_framework.validators import UniqueTogetherValidator, UniqueValidator

from core.models import Company
from customers.models import Customer
from orders.models import Order
from orders.tests.test_recalculate import company_user

from ..models import Payment
from ..views import PaymentViewSet

User = get_user_model()

URL = "/api/v1/payments/payments/"
NUMBER = "WEB-8bdEveLe1LdKxc9P"
TXN = "pi_3UaJ8eLk8bdEveLe1LdKxc9P"


def past_validation():
    """Switch off the serializer's uniqueness pre-check, as the race does."""
    return (
        patch.object(UniqueValidator, "__call__", return_value=None),
        patch.object(UniqueTogetherValidator, "__call__", return_value=None),
    )


@patch("payments.posting.post_payment")  # posting rules are accounting's tests
class PaymentCreateRaceTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Example Supply, Inc")
        self.customer = Customer.objects.create(
            first_name="Ada", last_name="Lovelace", email="ada@example.com",
            company=self.company,
        )
        self.order = Order.objects.create(
            customer=self.customer, company=self.company, grand_total=Decimal("100.00"),
        )
        self.client = APIClient()
        self.client.force_authenticate(user=company_user(self.company))

    def _body(self, **overrides):
        return {
            "order": str(self.order.pk),
            "payment_number": NUMBER,
            "payment_method": "credit_card",
            "payment_provider": "stripe",
            "payment_type": "payment",
            "transaction_id": TXN,
            "amount": "100.00",
            "net_amount": "100.00",
            "currency": "USD",
            "status": "captured",
            **overrides,
        }

    def _stored(self, *, company=None, order=None, **overrides):
        fields = {
            "order": order or self.order,
            "company": company or self.company,
            "payment_number": NUMBER,
            "payment_method": Payment.PaymentMethod.CREDIT_CARD,
            "payment_provider": Payment.PaymentProvider.STRIPE,
            "payment_type": Payment.PaymentType.PAYMENT,
            "transaction_id": TXN,
            "amount": Decimal("100.00"),
            "net_amount": Decimal("100.00"),
            "status": Payment.Status.CAPTURED,
            **overrides,
        }
        return Payment.objects.create(**fields)

    def _post_past_validation(self, body, **extra):
        unique, unique_together = past_validation()
        with unique, unique_together:
            return self.client.post(URL, body, format="json", **extra)

    def test_second_request_gets_400_once_the_first_has_committed(self, _post):
        """Not the race: a sequential duplicate is refused by the serializer."""
        first = self.client.post(URL, self._body(), format="json")
        self.assertEqual(first.status_code, 201, first.content)

        second = self.client.post(URL, self._body(), format="json")
        self.assertEqual(second.status_code, 400, second.content)
        self.assertEqual(Payment.objects.filter(payment_number=NUMBER).count(), 1)

    def test_insert_race_on_payment_number_returns_the_existing_row(self, _post):
        existing = self._stored()

        response = self._post_past_validation(self._body())

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["id"], str(existing.id))
        self.assertEqual(Payment.objects.count(), 1)

    def test_insert_race_on_transaction_id_returns_the_existing_row(self, _post):
        """Same gateway payment under another number: uniq_payment_txn rejects
        the INSERT and the row holding that transaction_id is returned."""
        existing = self._stored(payment_number="PAY-00001")

        response = self._post_past_validation(self._body())

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["id"], str(existing.id))
        self.assertEqual(Payment.objects.count(), 1)

    def test_insert_race_under_an_idempotency_key_returns_the_existing_row(self, _post):
        """The keyed path already holds a transaction when the INSERT fails;
        the recovery must still be able to read the winner's row."""
        existing = self._stored()

        response = self._post_past_validation(
            self._body(), HTTP_IDEMPOTENCY_KEY="click-1",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["id"], str(existing.id))
        self.assertEqual(Payment.objects.count(), 1)

    def test_another_companys_row_is_never_returned(self, _post):
        """payment_number is unique across companies. A clash with another
        tenant's row is not this caller's payment: the error surfaces and
        nothing of the other row is disclosed."""
        other = Company.objects.create(name="Other Supply, Inc")
        other_customer = Customer.objects.create(
            first_name="Bob", last_name="Other", email="bob@example.com", company=other,
        )
        other_order = Order.objects.create(customer=other_customer, company=other)
        self._stored(company=other, order=other_order)

        with self.assertRaises(IntegrityError):
            self._post_past_validation(self._body())
        self.assertEqual(Payment.objects.count(), 1)

    def test_superuser_clash_with_another_companys_row_is_a_conflict(self, _post):
        """The API service account is a superuser and sees every company. A
        clash with another tenant's payment is refused with 409 and none of
        that row's data, not answered with it."""
        other = Company.objects.create(name="Other Supply, Inc")
        other_customer = Customer.objects.create(
            first_name="Bob", last_name="Other", email="bob@example.com", company=other,
        )
        other_order = Order.objects.create(customer=other_customer, company=other)
        self._stored(company=other, order=other_order)
        self.client.force_authenticate(
            user=User.objects.create_superuser(username="service", password="pw"),
        )

        response = self._post_past_validation(self._body(company=str(self.company.pk)))

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(set(response.data), {"code", "detail"})
        self.assertEqual(response.data["code"], "payment_conflict")
        self.assertEqual(Payment.objects.count(), 1)

    def test_a_pending_row_is_not_returned_for_a_captured_payment(self, _post):
        """The reconcile webhook's "processing" event stores a PENDING row for
        the same transaction_id. A "captured" POST that loses to it must not
        be told 200: nothing was settled for it."""
        self._stored(payment_number="PAY-00001", status=Payment.Status.PENDING)

        response = self._post_past_validation(self._body())

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.data["code"], "payment_conflict")
        self.assertEqual(Payment.objects.get().status, Payment.Status.PENDING)

    def test_a_row_with_another_amount_or_order_is_a_conflict(self, _post):
        self._stored()
        other_order = Order.objects.create(customer=self.customer, company=self.company)

        for body in (self._body(amount="250.00", net_amount="250.00"),
                     self._body(order=str(other_order.pk))):
            response = self._post_past_validation(body)
            self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(Payment.objects.count(), 1)

    def test_integrity_error_with_no_matching_row_is_reraised(self, _post):
        """An IntegrityError that no existing payment explains is a real
        error, not a duplicate: do not swallow it."""
        with patch.object(
            PaymentViewSet, "perform_create",
            side_effect=IntegrityError("some other constraint"),
        ):
            with self.assertRaises(IntegrityError):
                self.client.post(URL, self._body(), format="json")
        self.assertEqual(Payment.objects.count(), 0)

    def test_a_refund_sharing_the_transaction_id_is_not_a_duplicate(self, _post):
        """uniq_payment_txn covers ``payment`` rows only. A refund carries its
        payment's transaction_id by design, so an IntegrityError on a refund
        POST is never answered with the original payment."""
        self._stored(payment_number="PAY-00001")
        with patch.object(
            PaymentViewSet, "perform_create",
            side_effect=IntegrityError("some other constraint"),
        ):
            with self.assertRaises(IntegrityError):
                self.client.post(
                    URL,
                    self._body(payment_number="REF-00001", payment_type="refund"),
                    format="json",
                )


@skipUnless(connection.vendor == "postgresql", "needs row-level lock waits (Postgres)")
@patch("payments.posting.post_payment")  # posting rules are accounting's tests
class PaymentCreateRacePostgresTests(TransactionTestCase):
    """The race for real: the winner's row is inserted but not yet committed
    when the loser's request arrives. The loser passes validation (it cannot
    see the row), its INSERT waits on the winner's unique-index entry, and
    fails once the winner commits."""

    def setUp(self):
        self.company = Company.objects.create(name="Example Supply, Inc")
        self.customer = Customer.objects.create(
            first_name="Ada", last_name="Lovelace", email="ada@example.com",
            company=self.company,
        )
        self.order = Order.objects.create(
            customer=self.customer, company=self.company, grand_total=Decimal("100.00"),
        )
        self.user = company_user(self.company)

    def _race(self, *, winner_status, **extra):
        body = {
            "order": str(self.order.pk),
            "payment_number": NUMBER,
            "payment_method": "credit_card",
            "payment_provider": "stripe",
            "payment_type": "payment",
            "transaction_id": TXN,
            "amount": "100.00",
            "net_amount": "100.00",
            "status": "captured",
        }
        result = {}

        def loser():
            try:
                client = APIClient()
                client.force_authenticate(user=self.user)
                result["response"] = client.post(URL, body, format="json", **extra)
            except Exception as exc:  # noqa: BLE001 - reported by the assertions below
                result["error"] = exc
            finally:
                connections.close_all()

        thread = threading.Thread(target=loser)
        with transaction.atomic():
            winner = Payment.objects.create(
                order=self.order,
                company=self.company,
                payment_number=NUMBER,
                payment_method=Payment.PaymentMethod.CREDIT_CARD,
                payment_provider=Payment.PaymentProvider.STRIPE,
                payment_type=Payment.PaymentType.PAYMENT,
                transaction_id=TXN,
                amount=Decimal("100.00"),
                net_amount=Decimal("100.00"),
                status=winner_status,
            )
            thread.start()
            # Commit only once the loser is really waiting on our row.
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
            self.assertEqual(len(waiting), 1, f"the loser never waited on our row: {result}")
        thread.join(timeout=90)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", result)
        return winner, result["response"]

    def test_loser_gets_the_winners_row(self, _post):
        winner, response = self._race(winner_status=Payment.Status.CAPTURED)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["id"], str(winner.id))
        self.assertEqual(Payment.objects.count(), 1)

    def test_loser_under_an_idempotency_key_gets_the_winners_row(self, _post):
        winner, response = self._race(
            winner_status=Payment.Status.CAPTURED, HTTP_IDEMPOTENCY_KEY="click-1",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["id"], str(winner.id))
        self.assertEqual(Payment.objects.count(), 1)

    def test_loser_to_a_pending_row_gets_a_conflict(self, _post):
        _winner, response = self._race(winner_status=Payment.Status.PENDING)

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.data["code"], "payment_conflict")
        self.assertEqual(Payment.objects.get().status, Payment.Status.PENDING)
