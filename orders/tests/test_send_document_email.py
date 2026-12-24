"""Emailing an invoice or a quote through the API.

``POST /api/v1/orders/sales-invoices/<id>/send-email/`` and
``POST /api/v1/orders/quotes/<id>/send-email/`` are the API side of the
"Email" button on both pages, through the same services.

What the API adds to the services: one send per document unless the caller
says ``resend``; a service account sends only to an address on file; and a
permission that exists only for the send.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from rest_framework.test import APIClient

from accounting.models import FiscalPeriod, JournalEntry
from accounting.tests.test_posting import make_posting_rules
from communications.models import EmailLog
from core.service_accounts import ensure_service_account, issue_api_key
from customers.models import CustomerContact
from orders.models import Quote, SalesInvoice
from payments.tests.test_record_payment import RecordPaymentBase

ROLES = [
    {"name": "sender", "label": "Sender", "kind": "service",
     "permissions": ["orders.view_salesinvoice", "orders.send_invoice_email",
                     "orders.view_quote", "orders.send_quote_email"]},
    # May edit both documents, but was never granted the send.
    {"name": "editor", "label": "Editor", "kind": "service",
     "permissions": ["orders.view_salesinvoice", "orders.change_salesinvoice",
                     "orders.view_quote", "orders.change_quote"]},
]


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class _Base(RecordPaymentBase):
    def setUp(self):
        super().setUp()
        make_posting_rules(self.company)
        self.api = APIClient()
        self.api.force_authenticate(user=self.user)
        self.quote = Quote.objects.create(
            customer=self.customer, company=self.company, grand_total=Decimal("100"),
        )
        self.invoice_url = f"/api/v1/orders/sales-invoices/{self.invoice.pk}/send-email/"
        self.quote_url = f"/api/v1/orders/quotes/{self.quote.pk}/send-email/"

    def service(self, name, role):
        svc = ensure_service_account(name, [role], company=self.company)
        _, raw = issue_api_key(svc, name=name)
        return APIClient(HTTP_AUTHORIZATION=f"Api-Key {raw}")


class SendInvoiceEmailTests(_Base):
    def test_the_first_send_issues_a_draft_and_mails_the_customer(self):
        self.assertEqual(self.invoice.status, SalesInvoice.Status.DRAFT)
        response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["status"], "sent")
        self.assertEqual(body["recipient"], "riley@example.com")
        self.assertEqual(body["invoice"]["status"], "sent")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["riley@example.com"])
        self.assertEqual(mail.outbox[0].attachments[0][0], f"{self.invoice.invoice_number}.pdf")
        log = EmailLog.objects.get()
        self.assertEqual((log.status, log.sent_by), (EmailLog.Status.SENT, self.user))
        # Issued: the sale is in the ledger.
        self.assertTrue(JournalEntry.objects.filter(company=self.company).exists())

    def test_a_repeat_sends_nothing_unless_it_says_resend(self):
        self.api.post(self.invoice_url, {}, format="json")
        again = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["status"], "already_sent")
        self.assertEqual(len(mail.outbox), 1)
        entries = JournalEntry.objects.filter(company=self.company).count()
        reminder = self.api.post(self.invoice_url, {"resend": True}, format="json")
        self.assertEqual(reminder.json()["status"], "sent")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(JournalEntry.objects.filter(company=self.company).count(), entries)

    def test_the_message_replaces_the_covering_line(self):
        self.api.post(self.invoice_url, {"message": "December consulting, as agreed."}, format="json")
        self.assertIn("December consulting, as agreed.", mail.outbox[0].body)

    def test_the_orders_contact_is_the_default_recipient(self):
        contact = CustomerContact.objects.create(
            customer=self.customer, first_name="Ada", last_name="Ng",
            email="ap@example.com",
        )
        self.order.contact = contact
        self.order.save(update_fields=["contact"])
        response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.json()["recipient"], "ap@example.com")

    def test_another_customers_contact_is_not_this_documents_recipient(self):
        from customers.models import Customer

        stranger = Customer.objects.create(
            first_name="Sam", last_name="Other", email="sam@other.test", company=self.company,
        )
        contact = CustomerContact.objects.create(
            customer=stranger, first_name="Sam", last_name="Other", email="sam@other.test",
        )
        self.order.contact = contact
        self.order.save(update_fields=["contact"])
        response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.json()["recipient"], "riley@example.com")
        self.assertEqual(mail.outbox[0].to, ["riley@example.com"])

    def test_no_posting_rule_refuses_before_anything_goes_out(self):
        from accounting.models import DocumentPostingRule

        DocumentPostingRule.objects.filter(company=self.company).delete()
        response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["status"], "no_posting_rule")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(EmailLog.objects.count(), 0)

    def test_a_void_or_canceled_invoice_is_not_sent(self):
        for status in (SalesInvoice.Status.VOID, SalesInvoice.Status.CANCELLED):
            SalesInvoice.objects.filter(pk=self.invoice.pk).update(status=status)
            response = self.api.post(self.invoice_url, {}, format="json")
            self.assertEqual(response.status_code, 400, response.content)
            self.assertEqual(response.json()["status"], "not_sendable")
        self.assertEqual(len(mail.outbox), 0)

    def test_a_closed_period_refuses_before_anything_goes_out(self):
        FiscalPeriod.objects.create(
            company=self.company, name="Closed",
            start_date=self.invoice.invoice_date.replace(day=1),
            end_date=self.invoice.invoice_date, status=FiscalPeriod.Status.CLOSED,
        )
        response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["status"], "period_closed")
        self.assertEqual(len(mail.outbox), 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.DRAFT)

    def test_a_provider_failure_is_502_and_can_be_tried_again(self):
        with patch("communications.services.EmailMultiAlternatives.send", side_effect=Exception("SMTP down")):
            response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.status_code, 502, response.content)
        self.assertEqual(response.json()["status"], "failed")
        self.assertNotIn("SMTP down", response.content.decode())
        self.assertEqual(EmailLog.objects.get().status, EmailLog.Status.FAILED)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.Status.DRAFT)
        self.assertEqual(self.api.post(self.invoice_url, {}, format="json").json()["status"], "sent")

    def test_no_address_and_a_bad_address(self):
        response = self.api.post(self.invoice_url, {"recipient_email": "not-an-address"}, format="json")
        self.assertEqual(response.status_code, 400)
        type(self.customer).objects.filter(pk=self.customer.pk).update(email="")
        response = self.api.post(self.invoice_url, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["status"], "no_email")
        self.assertEqual(len(mail.outbox), 0)

    def test_get_is_not_allowed_and_anonymous_is_refused(self):
        self.assertEqual(self.api.get(self.invoice_url).status_code, 405)
        self.assertIn(APIClient().post(self.invoice_url, {}, format="json").status_code, (401, 403))
        self.assertEqual(len(mail.outbox), 0)


class SendQuoteEmailTests(_Base):
    def test_a_draft_is_sent_and_marked_sent(self):
        response = self.api.post(self.quote_url, {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body["status"], body["recipient"]), ("sent", "riley@example.com"))
        self.assertEqual(body["quote"]["status"], "sent")
        self.assertEqual(mail.outbox[0].attachments[0][0], f"{self.quote.quote_number}.pdf")
        self.assertEqual(self.api.post(self.quote_url, {}, format="json").json()["status"], "already_sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_statuses_that_are_not_sent(self):
        for status in (Quote.Status.PENDING_APPROVAL, Quote.Status.EXPIRED, Quote.Status.SUPERSEDED,
                       Quote.Status.LOST, Quote.Status.CANCELLED):
            with self.subTest(status=status):
                Quote.objects.filter(pk=self.quote.pk).update(status=status)
                response = self.api.post(self.quote_url, {}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["status"], "not_sendable")
        self.assertEqual(len(mail.outbox), 0)

    def test_a_quote_flagged_for_approval_waits_for_it(self):
        from django.utils import timezone

        Quote.objects.filter(pk=self.quote.pk).update(requires_approval=True)
        response = self.api.post(self.quote_url, {}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("needs approval", response.json()["error"])
        Quote.objects.filter(pk=self.quote.pk).update(approved_at=timezone.now())
        self.assertEqual(self.api.post(self.quote_url, {}, format="json").json()["status"], "sent")

    def test_staff_may_send_to_an_address_they_type(self):
        response = self.api.post(self.quote_url, {"recipient_email": "buyer@elsewhere.test"}, format="json")
        self.assertEqual(response.json()["recipient"], "buyer@elsewhere.test")


@override_settings(API_KEY="", GOLDEN_ROLES=ROLES)
class SendEmailContractTests(_Base):
    def test_a_service_account_sends_only_to_an_address_on_file(self):
        CustomerContact.objects.create(
            customer=self.customer, first_name="Ada", last_name="Ng",
            email="AP@example.com",
        )
        api = self.service("mailer", "sender")
        for url in (self.invoice_url, self.quote_url):
            response = api.post(url, {"recipient_email": "attacker@elsewhere.test"}, format="json")
            self.assertEqual(response.status_code, 400, response.content)
            body = response.json()
            self.assertEqual(body["status"], "recipient_not_on_file")
            self.assertNotIn("riley@example.com", str(body))
        self.assertEqual(len(mail.outbox), 0)
        # A contact's address, whatever its case, is on file.
        response = api.post(self.invoice_url, {"recipient_email": "ap@EXAMPLE.com"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(mail.outbox[0].to, ["AP@example.com"])

    def test_change_permission_alone_does_not_send(self):
        api = self.service("clerk", "editor")
        for url in (self.invoice_url, self.quote_url):
            self.assertEqual(api.post(url, {}, format="json").status_code, 403)
        self.assertEqual(len(mail.outbox), 0)

    def test_another_companys_document_is_not_found(self):
        from core.models import Company

        other = Company.objects.create(name="Other Co")
        svc = ensure_service_account("outsider", ["sender"], company=other)
        _, raw = issue_api_key(svc, name="outsider")
        api = APIClient(HTTP_AUTHORIZATION=f"Api-Key {raw}")
        for url in (self.invoice_url, self.quote_url):
            self.assertEqual(api.post(url, {}, format="json").status_code, 404)
        self.assertEqual(len(mail.outbox), 0)
