"""Three things a service account can do only when its role says so by name.

- write the catalog (``products.add_product`` / ``change_product``), inside
  its own company;
- move an engagement to a stage (``crm.change_engagement``);
- send an order's confirmation email (``orders.send_order_confirmation``, a
  permission of its own: holding ``change_order`` is not enough).
"""

from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.mail.backends.base import BaseEmailBackend
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from core.models import Company, UserProfile
from core.service_accounts import ensure_service_account, issue_api_key
from crm import engagements
from crm.models import Pipeline
from customers.models import Customer
from orders.models import Order
from parties.models import Party
from products.models import Product

ROLES = [
    {"name": "desk", "label": "Desk", "kind": "service",
     "permissions": ["products.add_product", "products.change_product", "products.view_product",
                     "crm.change_engagement", "crm.view_engagement", "crm.view_stage",
                     "orders.view_order", "orders.send_order_confirmation"]},
    # Everything the desk holds on these models except the three that decide.
    {"name": "near", "label": "Near", "kind": "service",
     "permissions": ["products.view_product", "crm.view_engagement", "crm.view_stage",
                     "orders.view_order", "orders.change_order", "orders.add_order"]},
    # May send and may also edit orders: the pair an order desk would hold.
    {"name": "sender", "label": "Sender", "kind": "service",
     "permissions": ["orders.view_order", "orders.change_order", "orders.send_order_confirmation"]},
    {"name": "public", "label": "Public", "kind": "service", "permissions": ["orders.view_order"]},
]
PRODUCTS = "/api/v1/products/products/"


class BrokenBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        raise OSError("mail server unreachable")


@override_settings(API_KEY="", GOLDEN_ROLES=ROLES,
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ServiceCatalogMailStageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name="Example Supply, Inc")
        cls.other = Company.objects.create(name="Other Tenant LLC")

    def _api(self, name, role, *, pinned=True):
        svc = ensure_service_account(name, [role], company=self.company if pinned else None)
        _, raw = issue_api_key(svc, name=name)
        return APIClient(HTTP_AUTHORIZATION=f"Api-Key {raw}")

    # ---- catalog -------------------------------------------------------------

    def _product(self, company=None, **kwargs):
        kwargs.setdefault("title", "Widget")
        kwargs.setdefault("slug", f"widget-{Product.objects.count()}")
        return Product.objects.create(company=company or self.company, **kwargs)

    def test_a_role_with_the_catalog_permissions_creates_and_updates(self):
        api = self._api("desk", "desk")
        response = api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        product = Product.objects.get(slug="bolt")
        self.assertEqual(product.company_id, self.company.pk)
        response = api.patch(f"{PRODUCTS}{product.pk}/", {"visible_on_website": False}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        product.refresh_from_db()
        self.assertFalse(product.visible_on_website)

    def test_without_the_catalog_permissions_it_is_refused(self):
        api = self._api("near", "near")
        product = self._product()
        self.assertEqual(api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt"}, format="json").status_code, 403)
        self.assertEqual(
            api.patch(f"{PRODUCTS}{product.pk}/", {"title": "Changed"}, format="json").status_code, 403)
        product.refresh_from_db()
        self.assertEqual(product.title, "Widget")
        self.assertFalse(Product.objects.filter(slug="bolt").exists())

    def test_delete_needs_its_own_permission(self):
        api = self._api("desk", "desk")
        product = self._product()
        self.assertEqual(api.delete(f"{PRODUCTS}{product.pk}/").status_code, 403)
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())

    def test_it_cannot_write_another_companys_catalog(self):
        api = self._api("desk", "desk")
        theirs = self._product(company=self.other, title="Theirs")
        response = api.post(
            PRODUCTS, {"title": "Bolt", "slug": "bolt", "company": str(self.other.pk)}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        response = api.patch(f"{PRODUCTS}{theirs.pk}/", {"title": "Changed"}, format="json")
        self.assertEqual(response.status_code, 404, response.content)
        theirs.refresh_from_db()
        self.assertEqual(theirs.title, "Theirs")
        self.assertFalse(Product.objects.filter(slug="bolt").exists())

    def test_an_unpinned_account_cannot_write_the_catalog(self):
        api = self._api("loose", "desk", pinned=False)
        self.assertEqual(api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt"}, format="json").status_code, 403)

    def test_the_storefront_identity_never_writes_the_catalog(self):
        from core.storefront import ensure_storefront_identity

        user = ensure_storefront_identity()
        user.groups.first().permissions.add(*Permission.objects.filter(
            content_type__app_label="products", codename__in=["add_product", "change_product"]))
        UserProfile.objects.update_or_create(user=user, defaults={"company": self.company})
        api = APIClient()
        api.force_authenticate(User.objects.get(pk=user.pk))
        product = self._product()
        self.assertEqual(api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt"}, format="json").status_code, 403)
        self.assertEqual(
            api.patch(f"{PRODUCTS}{product.pk}/", {"title": "Changed"}, format="json").status_code, 403)

    def test_an_account_a_person_can_sign_in_to_is_not_a_service_account_here(self):
        from django.contrib.auth.models import Group

        human = User.objects.create_user("svc-human", password="x")
        UserProfile.objects.create(user=human, company=self.company)
        group = Group.objects.create(name="hand-made")
        group.permissions.add(*Permission.objects.filter(
            content_type__app_label="products", codename__in=["add_product", "change_product"]))
        human.groups.add(group)
        api = APIClient()
        api.force_authenticate(User.objects.get(pk=human.pk))
        self.assertEqual(api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt"}, format="json").status_code, 403)

    def test_it_reads_back_a_hidden_product_it_wrote(self):
        api = self._api("desk", "desk")
        response = api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt", "visible_on_website": False},
                            format="json")
        self.assertEqual(response.status_code, 201, response.content)
        pk = response.json()["id"]
        self.assertEqual(api.get(f"{PRODUCTS}{pk}/").status_code, 200)
        self.assertIn(pk, [row["id"] for row in api.get(PRODUCTS).json()["results"]])
        # Another company's hidden product stays out of sight.
        theirs = self._product(company=self.other, visible_on_website=False)
        self.assertEqual(api.get(f"{PRODUCTS}{theirs.pk}/").status_code, 404)

    def test_a_role_without_view_product_reads_the_public_catalog_only(self):
        api = self._api("public", "public")
        hidden = self._product(visible_on_website=False)
        shown = self._product(visible_on_website=True, is_active=True)
        self.assertEqual(api.get(f"{PRODUCTS}{hidden.pk}/").status_code, 404)
        self.assertEqual(api.get(f"{PRODUCTS}{shown.pk}/").status_code, 200)

    def test_a_related_product_must_be_in_the_same_company(self):
        api = self._api("desk", "desk")
        mine, theirs = self._product(), self._product(company=self.other)
        response = api.patch(f"{PRODUCTS}{mine.pk}/", {"related_products": [str(theirs.pk)]}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(theirs.related_products.exists())
        sibling = self._product()
        response = api.patch(f"{PRODUCTS}{mine.pk}/", {"related_products": [str(sibling.pk)]}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_a_signed_in_shopper_still_cannot_write_the_catalog(self):
        shopper = User.objects.create_user("shopper", password="x")
        api = APIClient()
        api.force_authenticate(shopper)
        self.assertEqual(api.post(PRODUCTS, {"title": "Bolt", "slug": "bolt"}, format="json").status_code, 403)

    # ---- stage moves ---------------------------------------------------------

    def _engagement(self, company=None):
        company = company or self.company
        party = Party.objects.create(company=company, kind=Party.Kind.ORGANISATION,
                                     display_name="Acme Widgets", origin=Party.Origin.ERP)
        return engagements.create(company=company, party=party)

    def _stage(self, key, company=None):
        return Pipeline.objects.get(company=company or self.company, key="sales").stages.get(key=key)

    def test_a_role_that_may_change_engagements_moves_one(self):
        api = self._api("desk", "desk")
        eng = self._engagement()
        target = self._stage("negotiation")
        response = api.post(f"/api/v1/crm/engagements/{eng.pk}/move/",
                            {"stage": str(target.pk), "note": "by the assistant"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        eng.refresh_from_db()
        self.assertEqual(eng.stage_id, target.pk)

    def test_a_move_needs_change_engagement(self):
        api = self._api("near", "near")
        eng = self._engagement()
        before = eng.stage_id
        response = api.post(f"/api/v1/crm/engagements/{eng.pk}/move/",
                            {"stage": str(self._stage("negotiation").pk)}, format="json")
        self.assertEqual(response.status_code, 403, response.content)
        eng.refresh_from_db()
        self.assertEqual(eng.stage_id, before)

    def test_win_lose_and_reopen_stay_closed_to_service_accounts(self):
        api = self._api("desk", "desk")
        eng = self._engagement()
        for action, body in (("win", {}), ("lose", {"loss_reason": "price"}), ("reopen", {})):
            with self.subTest(action=action):
                response = api.post(f"/api/v1/crm/engagements/{eng.pk}/{action}/", body, format="json")
                self.assertEqual(response.status_code, 403, response.content)
        eng.refresh_from_db()
        self.assertEqual(eng.status, "open")

    def test_a_move_stays_inside_the_company(self):
        api = self._api("desk", "desk")
        theirs = self._engagement(company=self.other)
        response = api.post(f"/api/v1/crm/engagements/{theirs.pk}/move/",
                            {"stage": str(self._stage("negotiation", self.other).pk)}, format="json")
        self.assertEqual(response.status_code, 404, response.content)
        mine = self._engagement()
        before = mine.stage_id
        response = api.post(f"/api/v1/crm/engagements/{mine.pk}/move/",
                            {"stage": str(self._stage("negotiation", self.other).pk)}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        mine.refresh_from_db()
        self.assertEqual(mine.stage_id, before)

    # ---- order confirmation --------------------------------------------------

    def _order(self, company=None, email="ada-confirm@example.com"):
        company = company or self.company
        customer = Customer.objects.create(first_name="Ada", last_name="Lovelace", email=email,
                                           company=company)
        return Order.objects.create(customer=customer, company=company, status=Order.Status.PENDING)

    def test_a_role_granted_the_send_permission_sends_once(self):
        api = self._api("desk", "desk")
        order = self._order()
        url = f"/api/v1/orders/orders/{order.pk}/send-confirmation/"
        response = api.post(url, {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["status"], "sent")
        self.assertEqual([m.to for m in mail.outbox], [["ada-confirm@example.com"]])
        response = api.post(url, {}, format="json")
        self.assertEqual(response.json()["status"], "already_sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_changing_orders_is_not_permission_to_send(self):
        api = self._api("near", "near")
        order = self._order()
        response = api.post(f"/api/v1/orders/orders/{order.pk}/send-confirmation/", {}, format="json")
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(mail.outbox, [])

    def test_a_role_that_can_also_edit_orders_cannot_send_twice(self):
        api = self._api("sender", "sender")
        order = self._order()
        base = f"/api/v1/orders/orders/{order.pk}/"
        self.assertEqual(api.post(f"{base}send-confirmation/", {}, format="json").json()["status"], "sent")
        response = api.patch(base, {"confirmation_sent_at": None}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertIsNotNone(order.confirmation_sent_at)
        response = api.post(f"{base}send-confirmation/", {}, format="json")
        self.assertEqual(response.json()["status"], "already_sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_an_order_cannot_be_pointed_at_another_companys_customer(self):
        api = self._api("sender", "sender")
        order = self._order()
        outsider = Customer.objects.create(first_name="Eve", last_name="Elsewhere",
                                           email="eve-confirm@example.com", company=self.other)
        response = api.patch(f"/api/v1/orders/orders/{order.pk}/", {"customer": str(outsider.pk)},
                             format="json")
        self.assertEqual(response.status_code, 400, response.content)
        order.refresh_from_db()
        self.assertNotEqual(order.customer_id, outsider.pk)

    def test_a_service_account_does_not_confirm_an_order_that_did_not_go_through(self):
        api = self._api("desk", "desk")
        for status in ("incomplete", "cancelled", "declined", "disputed"):
            with self.subTest(status=status):
                order = self._order(email=f"{status}-confirm@example.com")
                Order.objects.filter(pk=order.pk).update(status=status)
                response = api.post(f"/api/v1/orders/orders/{order.pk}/send-confirmation/", {}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(mail.outbox, [])

    def test_a_failed_send_can_be_tried_again(self):
        api = self._api("desk", "desk")
        order = self._order()
        url = f"/api/v1/orders/orders/{order.pk}/send-confirmation/"
        with override_settings(EMAIL_BACKEND="core.tests.test_service_catalog_mail_stage.BrokenBackend"):
            self.assertEqual(api.post(url, {}, format="json").status_code, 500)
        order.refresh_from_db()
        self.assertIsNone(order.confirmation_sent_at)
        self.assertEqual(api.post(url, {}, format="json").json()["status"], "sent")

    def test_it_cannot_send_for_another_companys_order(self):
        api = self._api("desk", "desk")
        theirs = self._order(company=self.other, email="eve-confirm@example.com")
        response = api.post(f"/api/v1/orders/orders/{theirs.pk}/send-confirmation/", {}, format="json")
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(mail.outbox, [])
