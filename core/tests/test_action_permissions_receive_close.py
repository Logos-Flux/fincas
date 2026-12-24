"""Receiving goods and closing a deal each need a permission made for it.

Both were closed to every service account (docs/identity-unification.md):
receiving moves stock and posts to the ledger, and winning or losing a deal
is an outcome, not an edit. ``purchasing.receive_purchaseorder`` and
``crm.close_engagement`` open them to a role that is granted them by name;
``change_`` alone still does not reach either.
"""

from __future__ import annotations

from decimal import Decimal

from django.test import override_settings
from rest_framework.test import APIClient

from core.service_accounts import ensure_service_account, issue_api_key
from crm import engagements
from crm.models import Engagement
from parties.models import Party
from purchasing.models import PurchaseOrder
from purchasing.tests.test_receiving import ReceivingBase

ROLES = [
    {"name": "dock", "label": "Dock", "kind": "service",
     "permissions": ["purchasing.view_purchaseorder", "purchasing.receive_purchaseorder",
                     "purchasing.view_poreceipt"]},
    {"name": "half-dock", "label": "Half dock", "kind": "service",
     "permissions": ["purchasing.view_purchaseorder", "purchasing.receive_purchaseorder"]},
    {"name": "only-closer", "label": "Only closer", "kind": "service",
     "permissions": ["crm.view_engagement", "crm.close_engagement"]},
    {"name": "buyer", "label": "Buyer", "kind": "service",
     "permissions": ["purchasing.view_purchaseorder", "purchasing.change_purchaseorder",
                     "purchasing.add_poreceipt", "purchasing.view_poreceipt"]},
    {"name": "closer", "label": "Closer", "kind": "service",
     "permissions": ["crm.view_engagement", "crm.change_engagement", "crm.close_engagement"]},
    {"name": "tasker", "label": "Tasker", "kind": "service",
     "permissions": ["crm.view_task", "crm.change_task"]},
    {"name": "task-reader", "label": "Task reader", "kind": "service",
     "permissions": ["crm.view_task", "crm.add_task"]},
    {"name": "mover", "label": "Mover", "kind": "service",
     "permissions": ["crm.view_engagement", "crm.change_engagement"]},
]


@override_settings(API_KEY="", GOLDEN_ROLES=ROLES)
class ReceiveAndCloseContractTests(ReceivingBase):
    def service(self, name, role):
        svc = ensure_service_account(name, [role], company=self.company)
        _, raw = issue_api_key(svc, name=name)
        return APIClient(HTTP_AUTHORIZATION=f"Api-Key {raw}")

    def test_receiving_needs_its_own_permission(self):
        url = f"/api/v1/purchasing/purchase-orders/{self.po.pk}/receive/"
        body = {"lines": [{"po_line_item": str(self.line_act.pk), "quantity_received": "4"}]}
        # Never sent to the supplier: a key does not receive against it.
        dock = self.service("dock-key", "dock")
        for unsent in (PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.PENDING_APPROVAL):
            PurchaseOrder.objects.filter(pk=self.po.pk).update(status=unsent)
            refused = dock.post(url, body, format="json")
            self.assertEqual(refused.status_code, 400, refused.content)
            self.assertIn("not been sent", " ".join(refused.json()["lines"]))
        PurchaseOrder.objects.filter(pk=self.po.pk).update(status=PurchaseOrder.Status.SENT)
        self.assertEqual(self.service("half-key", "half-dock").post(url, body, format="json").status_code, 403)
        self.assertEqual(self.service("buyer-key", "buyer").post(url, body, format="json").status_code, 403)
        self.assertEqual(self.on_hand(self.act), Decimal("0"))
        response = dock.post(url, body, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.on_hand(self.act), Decimal("4"))

    def test_another_companys_purchase_order_and_deal_are_not_found(self):
        from core.models import Company

        other = Company.objects.create(name="Other Co")
        outsider_dock = ensure_service_account("out-dock", ["dock"], company=other)
        outsider_closer = ensure_service_account("out-closer", ["closer"], company=other)
        dock = APIClient(HTTP_AUTHORIZATION=f"Api-Key {issue_api_key(outsider_dock, name='o1')[1]}")
        closer = APIClient(HTTP_AUTHORIZATION=f"Api-Key {issue_api_key(outsider_closer, name='o2')[1]}")
        PurchaseOrder.objects.filter(pk=self.po.pk).update(status=PurchaseOrder.Status.SENT)
        body = {"lines": [{"po_line_item": str(self.line_act.pk), "quantity_received": "4"}]}
        url = f"/api/v1/purchasing/purchase-orders/{self.po.pk}/receive/"
        self.assertEqual(dock.post(url, body, format="json").status_code, 404)
        self.assertEqual(self.on_hand(self.act), Decimal("0"))
        party = Party.objects.create(company=self.company, kind="organization", display_name="Acme")
        deal = engagements.create(company=self.company, party=party, title="Ours")
        self.assertEqual(closer.post(f"/api/v1/crm/engagements/{deal.pk}/win/", {}, format="json").status_code, 404)
        deal.refresh_from_db()
        self.assertEqual(deal.status, Engagement.Status.OPEN)

    def test_closing_a_deal_needs_its_own_permission(self):
        party = Party.objects.create(company=self.company, kind="organization", display_name="Acme")
        won = engagements.create(company=self.company, party=party, title="One")
        lost = engagements.create(company=self.company, party=party, title="Two")
        base = "/api/v1/crm/engagements/"
        mover = self.service("mover-key", "mover")
        self.assertEqual(mover.post(f"{base}{won.pk}/win/", {}, format="json").status_code, 403)
        self.assertEqual(
            mover.post(f"{base}{lost.pk}/lose/", {"loss_reason": "price"}, format="json").status_code, 403)
        only = self.service("only-key", "only-closer")
        self.assertEqual(only.post(f"{base}{won.pk}/win/", {}, format="json").status_code, 403)
        closer = self.service("closer-key", "closer")
        self.assertEqual(closer.post(f"{base}{won.pk}/win/", {}, format="json").status_code, 200)
        response = closer.post(f"{base}{lost.pk}/lose/", {"loss_reason": "price"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        won.refresh_from_db()
        lost.refresh_from_db()
        self.assertEqual((won.status, lost.status, lost.loss_reason),
                         (Engagement.Status.WON, Engagement.Status.LOST, "price"))
        # Reopening stays with a signed-in person.
        self.assertEqual(closer.post(f"{base}{won.pk}/reopen/", {}, format="json").status_code, 403)


    def test_a_tasks_status_moves_need_change_task(self):
        from crm import tasks
        from crm.models import Task

        party = Party.objects.create(company=self.company, kind="organization", display_name="Acme")
        deal = engagements.create(company=self.company, party=party, title="One")
        task = tasks.create(engagement=deal, title="Call back")
        base = f"/api/v1/crm/tasks/{task.pk}/"
        reader = self.service("reader-key", "task-reader")
        for verb in ("complete", "cancel", "reopen"):
            self.assertEqual(reader.post(f"{base}{verb}/", {}, format="json").status_code, 403, verb)
        tasker = self.service("tasker-key", "tasker")
        self.assertEqual(tasker.post(f"{base}complete/", {}, format="json").status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.status, Task.Status.DONE)
        self.assertEqual(tasker.post(f"{base}reopen/", {}, format="json").status_code, 200)
        self.assertEqual(tasker.post(f"{base}cancel/", {}, format="json").status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.status, Task.Status.CANCELLED)
        # Another company's task is not there for this key.
        from core.models import Company

        other = Company.objects.create(name="Other Co")
        their_party = Party.objects.create(company=other, kind="organization", display_name="Them")
        theirs = tasks.create(engagement=engagements.create(company=other, party=their_party, title="T"),
                              title="Not yours")
        response = tasker.post(f"/api/v1/crm/tasks/{theirs.pk}/complete/", {}, format="json")
        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, Task.Status.OPEN)
