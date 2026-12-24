from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.http import Http404
from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, PolymorphicProxySerializer, extend_schema
from rest_framework import status as http_status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import Throttled
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from core.client_ip import client_ip
from core.managers import scope_to_company
from core.models import Company
from core.permissions import PrincipalPermission
from core.plugins import signals
from core.plugins.dispatch import emit, suppressed
from core.storefront import is_storefront_user
from core.throttling import GuestOrderThrottle
from core.views import CompanyScopedViewSet

from . import guest_checkout
from .convert import convert_order_to_invoice, convert_quote_to_order
from .duplicate import duplicate_order, duplicate_quote
from .line_locks import order_line_move_locks
from .models import (
    Order,
    OrderLineItem,
    Quote,
    QuoteLineItem,
    SalesInvoice,
    ShipmentGroup,
    SubOrder,
    sales_stage_q,
)
from .serializers import (
    ENGAGEMENT_DOCS,
    GuestCheckoutErrorSerializer,
    GuestCheckoutSerializer,
    GuestOrderConfirmationSerializer,
    MoveLinesSerializer,
    OrderDetailSerializer,
    OrderLineItemSerializer,
    OrderListSerializer,
    QuoteDetailSerializer,
    QuoteLineItemSerializer,
    QuoteListSerializer,
    RecordPaymentSerializer,
    SalesInvoicePublicSerializer,
    SalesInvoiceSerializer,
    SendDocumentEmailSerializer,
    ShipmentGroupSerializer,
    SubOrderSerializer,
)

#: Longest buyer field (name, address, ...) a guest checkout stores.
GUEST_FIELD_MAX_CHARS = 1000


def _only_intent_taken(err):
    """True when a ValidationError is the intent's unique check and nothing else."""
    detail = err.detail
    if not isinstance(detail, dict) or set(detail) != {"stripe_payment_intent_id"}:
        return False
    errors = detail["stripe_payment_intent_id"]
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(getattr(e, "code", None) == "unique" for e in errors)
    )


def _emails_on_file(customer, contact=None) -> dict[str, str]:
    """Addresses the customer has given us, lowercased -> as stored."""
    # The document's contact counts only when it is this customer's: a
    # contact field pointed at someone else's person is not "on file".
    if contact is not None and (customer is None or contact.customer_id != customer.pk):
        contact = None
    found = [customer.email if customer else "", contact.email if contact else ""]
    if customer is not None:
        found += list(customer.contacts.exclude(email="").values_list("email", flat=True))
    return {email.strip().lower(): email.strip() for email in found if email and email.strip()}


def _send_document_email(request, found, *, kind, unsendable, send, default_recipient, serialize):
    """Email a quote or an invoice PDF to the customer, once.

    The API side of the "Email" button on both documents. Shared so the two
    actions cannot drift on the parts that matter:

    * the document row is locked while the email goes out, so two requests
      cannot both send; a document already sent answers ``already_sent``
      unless the body says ``resend``;
    * a key (a service account or the legacy shared key) sends only to an
      address on file for the customer
      (the customer, the document's contact, the customer's contacts). A
      model that can be talked into a recipient cannot mail a document out
      of the company. Staff may type any address, as on the screen.
    """
    from communications.models import EmailLog
    from core.service_accounts import is_service_account, legacy_api_username

    # A key, not a person: a service account, or the legacy shared key
    # (a superuser, so not a "service account", but still a machine).
    machine = is_service_account(request.user) or (
        request.user.get_username() == (legacy_api_username() or object())
    )
    body = SendDocumentEmailSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    data = body.validated_data

    def answer(status_text, code=http_status.HTTP_400_BAD_REQUEST, **extra):
        return Response({"status": status_text, **extra}, status=code)

    with transaction.atomic():
        # The row alone: its nullable relations cannot be locked on Postgres.
        document = type(found).objects.select_for_update().get(pk=found.pk)
        number = getattr(document, f"{kind}_number")
        needs_approval = getattr(document, "requires_approval", False) and not document.approved_at
        if document.status in unsendable or needs_approval:
            return answer(
                "not_sendable",
                error=(
                    f"{number} needs approval before it is sent to the customer."
                    if needs_approval else
                    f"{number} is {document.get_status_display().lower()}; it is not sent to the customer."
                ),
            )
        customer, contact = default_recipient(document)
        if contact is not None and (customer is None or contact.customer_id != customer.pk):
            contact = None
        on_file = _emails_on_file(customer, contact)
        asked = data["recipient_email"].strip()
        if asked:
            if machine and asked.lower() not in on_file:
                return answer(
                    "recipient_not_on_file",
                    error=f"{asked} is not an address on file for this customer.",
                )
            recipient = on_file.get(asked.lower(), asked)
        else:
            recipient = (contact.email.strip() if contact and contact.email else "") or (
                customer.email.strip() if customer and customer.email else ""
            )
        if not recipient:
            return answer("no_email", error="No email address on file for this customer.")
        if document.sent_at and not data["resend"]:
            return answer(
                "already_sent", http_status.HTTP_200_OK,
                sent_at=document.sent_at, **{kind: serialize(document)},
            )
        from accounting.posting import PostingError

        try:
            log = send(document, recipient, data["message"] or None)
        except DjangoValidationError as exc:
            # A draft invoice is posted by its first send; the period is
            # checked before anything goes out (R9.05).
            return answer("period_closed", error=" ".join(exc.messages))
        except PostingError as exc:
            # No posting rule for invoices: checked before anything goes out.
            return answer("no_posting_rule", http_status.HTTP_409_CONFLICT, error=str(exc))
        if log is None or log.status != EmailLog.Status.SENT:
            # The provider's own words stay in the EmailLog; a caller (and a
            # model behind it) is told only that it failed.
            return answer(
                "failed", http_status.HTTP_502_BAD_GATEWAY,
                error="The mail provider did not accept the message; nothing was sent.",
            )
    document.refresh_from_db()
    return answer("sent", http_status.HTTP_200_OK, recipient=recipient, **{kind: serialize(document)})


class QuoteViewSet(CompanyScopedViewSet):
    queryset = Quote.objects.select_related(
        "customer", "company", "engagement__stage", "engagement__next_task",
    ).prefetch_related("line_items")
    filterset_fields = ["status", "company", "customer", "sales_rep", "engagement"]
    # A revision joins its original's engagement, so the chain links must
    # stay inside the tenant.
    parent_links = [("original_quote", "company"), ("superseded_by", "company"),
                    ("amended_from", "company")]
    search_fields = ["quote_number", "customer__email"]
    ordering_fields = ["created_at", "grand_total"]
    # What each @action means for a service account's contract
    # (core.service_accounts.action_permissions). Unlisted actions stay refused.
    service_action_perms = {
        "transition": "change",
        "recalculate": "change",
        # duplicate answers with a copy of the source, so it needs view too.
        "duplicate": ("view", "add"),
        # Converting marks the quote accepted, wins its deal and answers
        # with the order (the existing one on a repeat).
        "convert_to_order": (
            "orders.change_quote", "orders.add_order", "orders.view_order",
            "crm.change_engagement",
        ),
        # Sends mail: only a role granted this by name (see Order.send_confirmation).
        "send_email": ("view", "orders.send_quote_email"),
    }
    # Not sent to a customer through the API. A quote waiting for approval
    # is approved first: sending a draft marks it sent, and that must not be
    # a way around the approval.
    UNSENDABLE = (
        Quote.Status.PENDING_APPROVAL, Quote.Status.EXPIRED, Quote.Status.SUPERSEDED,
        Quote.Status.LOST, Quote.Status.CANCELLED,
    )

    @action(detail=True, methods=["post"], url_path="send-email")
    def send_email(self, request, pk=None):
        """Email the quote PDF to the customer.

        The API side of the quote page's "Email": goes through
        ``communications.services.send_quote_email`` (PDF attached, logged,
        the quote stamped sent and a draft marked ``sent``).

        Body, all optional: ``recipient_email`` (default: the quote's
        contact, else the customer), ``message`` (replaces the standard
        covering line), ``resend`` (send again a quote already sent).

        Answers ``{"status": ...}``: ``sent`` (with ``recipient`` and the
        quote), ``already_sent`` (200, nothing sent), and as 400
        ``no_email``, ``not_sendable``, ``recipient_not_on_file`` (a service
        account may only send to an address on file for the customer); 502
        ``failed`` when the mail provider refused. A quote flagged
        ``requires_approval`` and not yet approved is ``not_sendable``.
        """
        from communications.services import send_quote_email

        return _send_document_email(
            request, self.get_object(), kind="quote", unsendable=self.UNSENDABLE,
            send=lambda quote, to, message: send_quote_email(
                quote=quote, recipient_email=to, triggered_by="manual",
                user=request.user, message_body=message,
            ),
            default_recipient=lambda quote: (quote.customer, quote.contact),
            serialize=lambda quote: QuoteDetailSerializer(quote).data,
        )

    def get_queryset(self):
        qs = super().get_queryset()
        # ``?sales_stage=`` keeps working for one release (spec 1.6),
        # translated to the engagement in the old vocabulary.
        stage = self.request.query_params.get("sales_stage")
        if stage:
            qs = qs.filter(sales_stage_q(stage))
        return qs

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        # The pipeline keys on quote payloads are read-compat (spec 1.6).
        response["Deprecation"] = "true"
        response["Link"] = f'<{ENGAGEMENT_DOCS}>; rel="deprecation"'
        return response

    def get_serializer_class(self):
        if self.action == "list":
            return QuoteListSerializer
        return QuoteDetailSerializer

    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate(self, request, pk=None):
        """Create a draft copy of this quote with a fresh number."""
        new_quote = duplicate_quote(self.get_object())
        return Response(
            QuoteDetailSerializer(new_quote).data,
            status=http_status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="recalculate")
    def recalculate(self, request, pk=None):
        """Server-side recalculation of aggregate fields from current line items."""
        quote = self.get_object()
        quote.recalculate_totals()
        quote.refresh_from_db()
        return Response(QuoteDetailSerializer(quote).data)

    @action(detail=True, methods=["post"], url_path="convert-to-order")
    def convert_to_order(self, request, pk=None):
        """Get-or-create the Sales Order for this quote.

        Idempotent: returns the existing order (200) if this quote was
        already converted, otherwise creates one (201). The `created` flag
        in the response body lets callers distinguish.

        The new order lands in PENDING and sends no email — advancing it is
        a separate, deliberate act.
        """
        order, created = convert_quote_to_order(
            self.get_object(), user=getattr(request.user, "userprofile", None)
        )
        body = OrderDetailSerializer(order).data
        body["created"] = created
        return Response(
            body,
            status=http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="transition")
    def transition(self, request, pk=None):
        """Guarded status transition. Body: ``{"status": "<new_status>"}``.

        Legal moves (``Quote.VALID_TRANSITIONS``) apply and return 200;
        illegal moves — including any move out of a terminal state — return
        400 with the pinned field-error envelope (``{"status": [...]}``).
        """
        quote = self.get_object()
        try:
            quote.transition_to(request.data.get("status"))
        except DjangoValidationError as exc:
            raise DRFValidationError({"status": exc.messages})
        quote.refresh_from_db()
        return Response(QuoteDetailSerializer(quote).data)


class QuoteLineItemViewSet(CompanyScopedViewSet):
    queryset = QuoteLineItem.objects.select_related("quote", "variant")
    serializer_class = QuoteLineItemSerializer
    filterset_fields = ["quote", "is_optional", "is_alternative"]
    company_field = None
    parent_links = [("quote", "company")]

    def get_queryset(self):
        return scope_to_company(
            super().get_queryset(), self.request, "quote__company"
        )


class OrderViewSet(CompanyScopedViewSet):
    queryset = Order.objects.select_related("customer", "company").prefetch_related("line_items", "sub_orders", "shipment_groups")
    filterset_fields = [
        "status", "payment_status", "fulfillment_status",
        "order_type", "company", "customer", "sales_rep",
        "stripe_payment_intent_id",
    ]
    search_fields = ["order_number", "customer__email", "external_id"]
    ordering_fields = ["order_date", "grand_total"]
    # What each @action means for a service account's contract
    # (core.service_accounts.action_permissions). Unlisted actions stay refused.
    service_action_perms = {
        # Sends mail, so no model permission covers it: a role must be granted
        # this one by name. One email per order (confirmation_sent_at is
        # read-only in the API), to the customer on the order.
        "send_confirmation": ("view", "orders.send_order_confirmation"),
        "transition": "change",
        "recalculate": "change",
        "duplicate": ("view", "add"),
        # Converting links the order's held deposits to the invoice and
        # re-settles the order, and answers with the invoice (the existing
        # one on a repeat).
        "convert_to_invoice": (
            "orders.view_order", "orders.change_order", "orders.add_salesinvoice",
            "orders.view_salesinvoice", "payments.change_payment",
        ),
    }
    # A service account never confirms an order that did not go through.
    NO_CONFIRMATION_STATUSES = frozenset({
        Order.Status.INCOMPLETE, Order.Status.CANCELLED,
        Order.Status.DECLINED, Order.Status.DISPUTED,
    })

    def get_serializer_class(self):
        if self.action == "list":
            return OrderListSerializer
        return OrderDetailSerializer

    @extend_schema(
        description=(
            "Create an order. Staff and integrations post the full order "
            "(`OrderDetail`). The storefront identity (guest checkout) posts "
            "`GuestCheckoutRequest`: the server prices each line from the "
            "variant's public price, computes the totals, checks stock without "
            "reserving it, and answers `GuestOrderConfirmation`. A refused "
            "guest checkout answers 400 `GuestCheckoutError` and creates "
            "nothing; branch on `code` (and each line's `code`), never on "
            "`detail`."
        ),
        request=PolymorphicProxySerializer(
            component_name="OrderCreate",
            serializers=[OrderDetailSerializer, GuestCheckoutSerializer],
            resource_type_field_name=None,
        ),
        responses={
            201: PolymorphicProxySerializer(
                component_name="OrderCreateResponse",
                serializers=[OrderDetailSerializer, GuestOrderConfirmationSerializer],
                resource_type_field_name=None,
            ),
            200: OpenApiResponse(
                OrderDetailSerializer,
                description=(
                    "An Idempotency-Key or Stripe PaymentIntent already made this order. "
                    "Guest checkout answers its narrow confirmation instead."
                ),
            ),
            409: OpenApiResponse(
                GuestCheckoutErrorSerializer,
                description=(
                    "Guest checkout: this Idempotency-Key already made an order for a "
                    "different email or cart (`code: idempotency_key_reused`)."
                ),
            ),
            400: OpenApiResponse(
                GuestCheckoutErrorSerializer,
                description=(
                    "Guest checkout refused (storefront identity); a missing email "
                    "answers `{\"guest_email\": [...]}`. Staff creates answer DRF's "
                    "field-error envelope."
                ),
            ),
            429: OpenApiResponse(
                description=(
                    "Guest checkout rate limit (per client IP, `GOLDEN_GUEST_ORDER_RATE`); "
                    "nothing was created."
                ),
            ),
            503: OpenApiResponse(
                description=(
                    "Guest checkout unavailable (`code: guest_checkout_unavailable`): "
                    "the instance does not have exactly one Company."
                ),
            ),
        },
    )
    def create(self, request, *args, **kwargs):
        # Idempotent creation (F-033): the Idempotency-Key header carries
        # the dedup key, falling back to body external_id. A blank key
        # skips dedup and always creates (back-compat path) — mirroring
        # payments.charge_with_idempotency. The lookup is company-scoped
        # under select_for_update and held through creation, so retried
        # POSTs get the original order with 200 instead of a duplicate.
        if is_storefront_user(request.user):
            # Guest checkout is anonymous: rate-limit it per client IP, before
            # any lookup or write (replays count too).
            throttle = GuestOrderThrottle()
            if not throttle.allow_request(request, self):
                raise Throttled(wait=throttle.wait())
            # Guest checkout keeps its own key handling (OP #3431): the generic
            # lookup below is company-scoped to a profile the storefront
            # identity doesn't have, so it never found a guest order.
            return self._storefront_guest_create(request)
        body = request.data if hasattr(request.data, "get") else {}
        header_key = (request.headers.get("Idempotency-Key") or "").strip()
        body_key = str(body.get("external_id") or "").strip()
        key = header_key or body_key
        if not key:
            return self._create(request, *args, **kwargs)
        with transaction.atomic():
            existing = (
                scope_to_company(Order.objects.select_for_update(), request)
                .filter(external_id=key)
                .first()
            )
            if existing is not None:
                return Response(self._replay(existing), status=http_status.HTTP_200_OK)
            if header_key and not body_key and isinstance(request.data, dict):
                # Persist the header key so the retried POST finds this order.
                request.data["external_id"] = header_key
            return self._create(request, *args, **kwargs)

    def _create(self, request, *args, **kwargs):
        # Guest checkout (storefront identity) never gets here: create()
        # hands it to _storefront_guest_create before the generic key block.
        return self._create_once_per_intent(request, *args, **kwargs)

    def _create_once_per_intent(self, request, *args, **kwargs):
        """Create, answering a duplicate Stripe PaymentIntent with its order.

        The checkout's own create and a webhook backstop race for the same
        intent, usually without an Idempotency-Key. ``uniq_order_stripe_pi``
        guarantees one order per intent; the loser gets the winner's order
        with 200, whether the winner committed before the loser started (the
        lookup below), between that lookup and validation (the serializer's
        unique check) or while it was inserting (the IntegrityError). The
        lookup is the fail-closed company-scoped queryset, so another
        company's order is never returned and its conflict still raises.
        The existing order is returned as-is; the rest of the body is not
        compared (an intent pays for exactly one order, whoever posts it).
        """
        body = request.data if hasattr(request.data, "get") else {}
        intent_id = str(body.get("stripe_payment_intent_id") or "").strip()
        if intent_id:
            existing = self._order_for_intent(intent_id)
            if existing is not None:
                return Response(self._replay(existing), status=http_status.HTTP_200_OK)
        try:
            # A savepoint, so the failed INSERT leaves the caller's transaction
            # usable for the recovery SELECT (create() may already be inside
            # the Idempotency-Key block's atomic).
            with transaction.atomic():
                return super().create(request, *args, **kwargs)
        except DRFValidationError as err:
            # The winner committed after the lookup above but before this
            # request's validation: the serializer's own unique check on the
            # intent refuses it. Replay only when that is the whole error.
            taken = intent_id and _only_intent_taken(err)
            existing = self._order_for_intent(intent_id) if taken else None
            if existing is None:
                raise
            return Response(self._replay(existing), status=http_status.HTTP_200_OK)
        except IntegrityError as err:
            message = str(err)
            on_intent_index = (
                "uniq_order_stripe_pi" in message or "stripe_payment_intent_id" in message
            )
            existing = self._order_for_intent(intent_id) if intent_id and on_intent_index else None
            if existing is None:
                raise
            return Response(self._replay(existing), status=http_status.HTTP_200_OK)

    def _replay(self, order):
        """An already-created order, answered to a repeated POST.

        The storefront identity only ever sees the guest confirmation, never
        the staff serializer (costs, metadata, IP), whichever path replays.
        """
        if is_storefront_user(self.request.user):
            return GuestOrderConfirmationSerializer(order).data
        return self.get_serializer(order).data

    def _order_for_intent(self, intent_id):
        return self.get_queryset().filter(stripe_payment_intent_id=intent_id).first()

    def _storefront_guest_create(self, request):
        """Create a guest order, with its cart lines, under the storefront identity.

        Accepts the storefront checkout shape (email, customer_name,
        company_name, shipping_address, payment_method, po_number, notes,
        coupon_code, ``lines``) and persists a whitelisted order header plus
        one line per posted variant (OP #3426, ``orders.guest_checkout``).
        The server prices every line and computes the totals; client-supplied
        prices, totals, status, discounts, company and customer are never
        read. Lines are checked against stock but never reserve it.

        Header, shipment group and lines land in one transaction, and every
        line is validated before anything is written, so a refused checkout
        creates nothing and burns no order number. Guest orders require
        exactly one Company in the database: with several tenants there is no
        unambiguous owner for an anonymous order, so guest checkout fails
        closed (503) instead of guessing.
        """
        companies = list(Company.objects.all()[:2])
        if len(companies) != 1:
            return Response(
                {
                    "code": "guest_checkout_unavailable",
                    "error": "guest checkout is not available",
                },
                status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        company = companies[0]

        body = request.data if hasattr(request.data, "get") else {}
        email = body.get("guest_email") or body.get("email") or ""
        email = email.strip() if isinstance(email, str) else ""
        if not email:
            raise DRFValidationError(
                {"guest_email": ["This field is required for guest checkout."]}
            )
        try:
            ref = guest_checkout.idempotency_ref(request.headers.get("Idempotency-Key"))
        except guest_checkout.CheckoutRefused as refused:
            return Response(refused.body, status=http_status.HTTP_400_BAD_REQUEST)
        fingerprint = guest_checkout.checkout_fingerprint(email, body)
        with transaction.atomic():
            if ref:
                # Held until this transaction ends, so a concurrent submit with
                # the same key waits here and then finds this order.
                try:
                    guest_checkout.lock_idempotency_ref(ref)
                except OperationalError as exc:
                    if getattr(getattr(exc, "__cause__", None), "pgcode", None) != "55P03":
                        raise
                    # lock_not_available: the first submit is still running.
                    # 503, not a refusal: the order may be about to exist.
                    return Response(
                        {"code": guest_checkout.CHECKOUT_IN_PROGRESS,
                         "detail": "This checkout is still being placed. Try again shortly."},
                        status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
                existing = guest_checkout.order_for_ref(company, ref)
                if existing is not None:
                    if existing.external_id == ref + fingerprint:
                        return Response(GuestOrderConfirmationSerializer(existing).data,
                                        status=http_status.HTTP_200_OK)
                    return Response(guest_checkout.key_reused(),
                                    status=http_status.HTTP_409_CONFLICT)
            return self._storefront_guest_insert(request, company, body, email,
                                                 ref + fingerprint if ref else "")

    def _storefront_guest_insert(self, request, company, body, email, external_id):
        """Price the lines and write the guest order; the caller holds the atomic."""
        try:
            priced = guest_checkout.price_lines(body.get("lines"))
        except guest_checkout.CheckoutRefused as refused:
            return Response(refused.body, status=http_status.HTTP_400_BAD_REQUEST)

        # Only the whitelisted buyer fields, as short strings. A client
        # ``metadata`` object is never read: an anonymous caller must not plant
        # keys golden code owns, or park a large blob on the order.
        metadata = {}
        for key in ("customer_name", "company_name", "shipping_address", "payment_method",
                    "coupon_code"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                metadata[key] = value.strip()[:GUEST_FIELD_MAX_CHARS]

        data = {
            "company": company.pk,
            "order_type": Order.OrderType.SALES,
            "channel": "storefront",
            "external_source": "storefront",
            "guest_email": email,
            "customer_message": body.get("customer_message") or body.get("notes") or "",
            "customer_po_number": body.get("customer_po_number") or body.get("po_number") or "",
            "payment_terms": body.get("payment_method") or "",
            "metadata": metadata,
            "external_id": external_id,
        }
        # The client past the deployment's proxies, not the proxy itself.
        ip_address = client_ip(request)
        if ip_address:
            data["ip_address"] = ip_address

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            # order_placed is emitted below, once the lines and totals exist:
            # durable outbox consumers build their rows at emit time, and the
            # INSERT's own emit would hand them an order with no lines and $0.
            with suppressed():
                self.perform_create(serializer)
            order = serializer.instance
            # The order editor's default: one "Shipment 1" group, model defaults.
            group = ShipmentGroup.objects.create(order=order, name="Shipment 1", sort_order=0)
            # bulk_create, then one recalculation (as convert_quote_to_order):
            # a per-line save() would recalculate the order once per line.
            OrderLineItem.objects.bulk_create([
                OrderLineItem(
                    order=order,
                    shipment_group=group,
                    sort_order=position,
                    variant=line.variant,
                    item_name=guest_checkout.item_name(line.variant),
                    sku=line.variant.sku,
                    quantity=line.quantity,
                    selling_uom=line.variant.selling_uom or "each",
                    unit_price_ex_tax=line.unit_price,
                    unit_price_inc_tax=line.unit_price,
                    list_price=line.variant.retail_price or line.unit_price,
                    line_total_ex_tax=line.line_total,
                    line_total_inc_tax=line.line_total,
                    lead_time_days=line.variant.lead_time_days,
                )
                for position, line in enumerate(priced)
            ])
            order.recalculate_totals()
            emit(signals.order_placed, Order, order, order=order)
        return Response(
            GuestOrderConfirmationSerializer(order).data,
            status=http_status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate(self, request, pk=None):
        """Create a draft copy of this order with a fresh number."""
        new_order = duplicate_order(self.get_object())
        return Response(
            OrderDetailSerializer(new_order).data,
            status=http_status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="recalculate")
    def recalculate(self, request, pk=None):
        """Server-side recalculation of aggregate fields from current line items."""
        order = self.get_object()
        order.recalculate_totals()
        order.refresh_from_db()
        return Response(OrderDetailSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="convert-to-invoice")
    def convert_to_invoice(self, request, pk=None):
        """Get-or-create the SalesInvoice for this order.

        Idempotent: returns the existing invoice (200) if one already
        exists, otherwise creates a draft invoice (201). The `created`
        flag in the response body lets callers distinguish.
        """
        invoice, created = convert_order_to_invoice(self.get_object())
        body = SalesInvoiceSerializer(invoice).data
        body["created"] = created
        return Response(
            body,
            status=http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="send-confirmation")
    def send_confirmation(self, request, pk=None):
        """Send order confirmation email. Called by worker after line items are created."""
        from communications.services import send_order_confirmation
        from core.service_accounts import is_service_account

        order = self.get_object()
        if order.confirmation_sent_at:
            return Response({"status": "already_sent", "order_number": order.order_number})
        if not order.customer or not order.customer.email:
            return Response({"status": "no_email"}, status=400)
        if is_service_account(request.user) and order.status in self.NO_CONFIRMATION_STATUSES:
            return Response(
                {"status": "not_confirmable",
                 "error": f"An order that is {order.status} is not confirmed to the customer."},
                status=400,
            )
        # Claim the send before sending, so two requests cannot both send.
        claimed = Order.objects.filter(pk=order.pk, confirmation_sent_at__isnull=True).update(
            confirmation_sent_at=timezone.now()
        )
        if not claimed:
            return Response({"status": "already_sent", "order_number": order.order_number})

        log = send_order_confirmation(
            order=order,
            recipient_email=order.customer.email,
            triggered_by="auto",
            user=request.user,
        )
        if log and log.status == "sent":
            return Response({"status": "sent", "order_number": order.order_number})
        # Nothing went out: give the claim back so it can be tried again.
        Order.objects.filter(pk=order.pk).update(confirmation_sent_at=None)
        return Response(
            {"status": "failed", "error": log.error_message if log else "blocked"},
            status=500,
        )

    @action(detail=True, methods=["post"], url_path="transition")
    def transition(self, request, pk=None):
        """Guarded status transition. Body: ``{"status": "<new_status>"}``.

        Legal moves (``Order.VALID_TRANSITIONS``) apply and return 200;
        illegal moves — including any move out of a terminal state — return
        400 with the pinned field-error envelope (``{"status": [...]}``).
        Derived writers (sub-order roll-up, payment reconcile) and the ERP
        staff form bypass this map deliberately.
        """
        order = self.get_object()
        try:
            order.transition_to(request.data.get("status"))
        except DjangoValidationError as exc:
            raise DRFValidationError({"status": exc.messages})
        order.refresh_from_db()
        return Response(OrderDetailSerializer(order).data)


class OrderLineItemViewSet(CompanyScopedViewSet):
    queryset = OrderLineItem.objects.select_related("order", "variant", "sub_order")
    serializer_class = OrderLineItemSerializer
    filterset_fields = ["order", "fulfillment_status", "sub_order", "shipment_group"]
    search_fields = ["sku", "item_name"]
    company_field = None
    parent_links = [("order", "company")]

    def get_queryset(self):
        return scope_to_company(
            super().get_queryset(), self.request, "order__company"
        )


class ShipmentGroupViewSet(CompanyScopedViewSet):
    """``shipment-groups/``: the shipments an order is split into.

    Each names where its lines ship from (a warehouse, or a supplier for a
    drop ship); an order line joins one through its ``shipment_group``. No
    DELETE: purchase orders and pick tickets point at the shipment they were
    raised for, so an emptied shipment is left in place.
    """

    queryset = ShipmentGroup.objects.filter(order__isnull=False).select_related(
        "order", "warehouse", "supplier"
    )
    serializer_class = ShipmentGroupSerializer
    filterset_fields = ["order", "fulfillment_type", "warehouse", "supplier"]
    ordering_fields = ["sort_order", "name"]
    http_method_names = ["get", "post", "patch", "head", "options"]
    # move_lines changes order lines and answers with the shipment.
    service_action_perms = {
        "move_lines": ("view", "orders.change_orderlineitem", "orders.view_orderlineitem"),
    }
    company_field = None
    parent_links = [("order", "company"), ("warehouse", "company"), ("supplier", "company")]

    def get_queryset(self):
        return scope_to_company(
            super().get_queryset(), self.request, "order__company"
        )

    @action(detail=True, methods=["post"], url_path="move-lines")
    def move_lines(self, request, pk=None):
        """Move order lines into this shipment, all or none.

        Body: ``{"lines": [<order line uuid>, ...]}``. Every line must be on
        this shipment's order, and none may have started fulfilment
        (``orders.line_locks``): otherwise 400 with the reason per line under
        ``lines`` and nothing moves. Answers with the shipment and ``moved``,
        the ids that changed shipment.
        """
        group = self.get_object()
        body = MoveLinesSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        wanted = list(dict.fromkeys(body.validated_data["lines"]))
        with transaction.atomic():
            lines = {
                line.pk: line
                for line in OrderLineItem.objects.select_for_update().filter(
                    pk__in=wanted, order_id=group.order_id
                )
            }
            locks = order_line_move_locks(group.order)
            errors = {}
            for line_id in wanted:
                line = lines.get(line_id)
                if line is None:
                    errors[str(line_id)] = "Not a line of this shipment's order."
                elif line.shipment_group_id != group.pk and line_id in locks:
                    errors[str(line_id)] = locks[line_id]["reason"]
            if errors:
                raise DRFValidationError({"lines": errors})
            moving = [pk for pk, line in lines.items() if line.shipment_group_id != group.pk]
            OrderLineItem.objects.filter(pk__in=moving).update(
                shipment_group=group, updated_at=timezone.now()
            )
        data = ShipmentGroupSerializer(group).data
        data["moved"] = [str(pk) for pk in wanted if pk in moving]
        return Response(data)


class SubOrderViewSet(CompanyScopedViewSet):
    queryset = SubOrder.objects.select_related("order", "warehouse", "supplier")
    serializer_class = SubOrderSerializer
    filterset_fields = ["order", "status", "is_drop_ship"]
    search_fields = ["sub_order_number", "tracking_number"]
    # A sub-order's status rolls up to its order (orders/signals.py).
    service_action_perms = {"transition": ("change", "orders.change_order")}
    company_field = None
    parent_links = [("order", "company")]

    def get_queryset(self):
        return scope_to_company(
            super().get_queryset(), self.request, "order__company"
        )

    @action(detail=True, methods=["post"], url_path="transition")
    def transition(self, request, pk=None):
        """Guarded status transition. Body: ``{"status": "<new_status>"}``.

        Legal moves (``SubOrder.VALID_TRANSITIONS``) apply and return 200 —
        a legal move still rolls up to the parent order via the post_save
        signal, and the terminal-status guard there still holds. Illegal
        moves — including any move out of ``returned``/``cancelled`` —
        return 400 with the pinned field-error envelope
        (``{"status": [...]}``).
        """
        sub_order = self.get_object()
        try:
            sub_order.transition_to(request.data.get("status"))
        except DjangoValidationError as exc:
            raise DRFValidationError({"status": exc.messages})
        sub_order.refresh_from_db()
        return Response(SubOrderSerializer(sub_order).data)


class SalesInvoiceViewSet(CompanyScopedViewSet):
    """Staff-facing CRUD on SalesInvoice. Authenticated."""

    queryset = SalesInvoice.objects.select_related(
        "order", "order__customer", "company"
    )
    serializer_class = SalesInvoiceSerializer
    filterset_fields = ["status", "company", "order", "payment_terms"]
    search_fields = ["invoice_number", "order__order_number"]
    ordering_fields = ["invoice_date", "grand_total", "due_date"]
    # record_payment posts to the ledger, which no add_/change_ permission
    # describes, so it has a permission of its own (as sending mail does):
    # a role that may edit invoices or create Payment rows cannot book money
    # by holding those alone.
    service_action_perms = {
        "recalculate": "change",
        "record_payment": ("view", "payments.record_payment", "payments.view_payment"),
        # Sends mail, and a draft's first send issues it (posts the sale).
        "send_email": ("view", "orders.send_invoice_email"),
    }
    UNSENDABLE = (SalesInvoice.Status.VOID, SalesInvoice.Status.CANCELLED)

    @action(detail=True, methods=["post"], url_path="send-email")
    def send_email(self, request, pk=None):
        """Email the invoice PDF to the customer.

        The API side of the invoice page's "Email": goes through
        ``communications.services.send_invoice_email``. **The first send of
        a draft invoice issues it**: it becomes ``sent`` and its sale is
        posted to the ledger on the invoice date; a closed fiscal period
        refuses before anything goes out (400 ``period_closed``).

        Body and answers as for a quote's ``send-email``. The default
        recipient is the order's contact, else the customer.
        """
        from communications.services import send_invoice_email

        return _send_document_email(
            request, self.get_object(), kind="invoice", unsendable=self.UNSENDABLE,
            send=lambda invoice, to, message: send_invoice_email(
                invoice=invoice, recipient_email=to, triggered_by="manual",
                user=request.user, message_body=message,
            ),
            default_recipient=lambda invoice: (invoice.order.customer, invoice.order.contact),
            serialize=lambda invoice: SalesInvoiceSerializer(invoice).data,
        )

    def perform_update(self, serializer):
        # A status change out of draft posts the invoice (SalesInvoice.save):
        # a closed fiscal period refuses with a Django ValidationError, which
        # is the caller's error (400 with the period named), not a 500.
        try:
            super().perform_update(serializer)
        except DjangoValidationError as exc:
            raise DRFValidationError({"status": exc.messages})

    def perform_create(self, serializer):
        try:
            super().perform_create(serializer)
        except DjangoValidationError as exc:
            raise DRFValidationError({"status": exc.messages})

    @action(detail=True, methods=["post"], url_path="recalculate")
    def recalculate(self, request, pk=None):
        """Re-snapshot invoice financials from the parent Order. Skips PAID/VOID/CANCELLED."""
        invoice = self.get_object()
        invoice.recalculate_totals()
        invoice.refresh_from_db()
        return Response(SalesInvoiceSerializer(invoice).data)

    @action(detail=True, methods=["post"], url_path="record-payment")
    def record_payment(self, request, pk=None):
        """Record money received on this invoice outside any gateway.

        The API side of the invoice page's "Record payment" (R1.16): a check,
        wire, bank transfer or cash goes through
        ``payments.services.record_payment``, so the balance check, the
        fiscal-period check, the ledger posting and the settling of the
        invoice and its order are the same as on the screen.

        Body: ``amount`` (required), ``payment_date`` (ISO date, default
        today; the day the money arrived), ``payment_method`` (default
        ``check``), ``reference`` (check or transaction number), ``notes``,
        ``idempotency_key`` (or the ``Idempotency-Key`` header; at most 64
        characters). A retry with the same key answers 200 with the payment
        already recorded; a key that belongs to a different invoice or amount
        is 409 ``payment_conflict``.

        Answers ``{"created", "payment", "invoice"}``, 201 when recorded.
        Refusals: 400 ``payment_refused`` (amount not positive or over the
        balance, void or canceled invoice), 400 ``period_closed``, 409
        ``no_posting_rule``.
        """
        from accounting.posting import NoPostingRule, PostingError
        from payments.models import Payment
        from payments.serializers import PaymentDetailSerializer
        from payments.services import PaymentRefused, record_payment

        invoice = self.get_object()
        body = RecordPaymentSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        key = (request.headers.get("Idempotency-Key") or "").strip() or data.get("idempotency_key", "")
        if len(key) > 64:
            return Response(
                {"code": "invalid", "detail": "The idempotency key takes at most 64 characters."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        def refused(code, detail, status=http_status.HTTP_400_BAD_REQUEST):
            return Response({"code": code, "detail": detail}, status=status)

        if invoice.status in (SalesInvoice.Status.VOID, SalesInvoice.Status.CANCELLED):
            return refused(
                "payment_refused",
                f"{invoice.invoice_number} is {invoice.get_status_display().lower()}; it cannot take a payment.",
            )
        existing = (
            scope_to_company(Payment.objects.all(), request).filter(idempotency_key=key).first()
            if key else None
        )
        if existing is not None and not (
            existing.invoice_id == invoice.pk
            and existing.amount == data["amount"]
            and existing.payment_type == Payment.PaymentType.PAYMENT
            # A payment since refunded or canceled is not "already recorded".
            and existing.status in (Payment.Status.CAPTURED, Payment.Status.SETTLED)
        ):
            return refused(
                "payment_conflict",
                "That idempotency key already names a different payment; nothing was recorded.",
                http_status.HTTP_409_CONFLICT,
            )
        try:
            payment = record_payment(
                invoice=invoice,
                amount=data["amount"],
                # Today in the company's zone, not UTC's: late on the last
                # evening of a month the two differ, and with them the period.
                payment_date=data.get("payment_date") or timezone.localdate(),
                payment_method=data.get("payment_method") or Payment.PaymentMethod.CHECK,
                reference=data.get("reference", ""),
                notes=data.get("notes", ""),
                received_by=request.user.get_username(),
                idempotency_key=key,
            )
        except NoPostingRule as exc:
            return refused("no_posting_rule", str(exc), http_status.HTTP_409_CONFLICT)
        except (PaymentRefused, PostingError) as exc:
            return refused("payment_refused", str(exc))
        except DjangoValidationError as exc:
            # The payment's date falls in a closed fiscal period (R9.06).
            return refused("period_closed", " ".join(exc.messages))
        if payment.invoice_id != invoice.pk:
            # The key was taken by another tenant's payment between the
            # scoped check above and the service's own lookup.
            return refused(
                "payment_conflict",
                "That idempotency key already names a different payment; nothing was recorded.",
                http_status.HTTP_409_CONFLICT,
            )
        invoice.refresh_from_db()
        return Response(
            {
                "created": existing is None,
                "payment": PaymentDetailSerializer(payment).data,
                "invoice": SalesInvoiceSerializer(invoice).data,
            },
            status=http_status.HTTP_201_CREATED if existing is None else http_status.HTTP_200_OK,
        )


@api_view(["POST"])
@permission_classes([PrincipalPermission])
def sales_invoice_reconcile(request, token):
    """Reconcile a Stripe payment back to SalesInvoice + Order + Payment.

    Called by the Qwik webhook after verifying the Stripe signature.
    Authenticated via the standard DRF API key middleware (staff-level).
    Idempotent: keyed on `stripe_payment_intent_id` — duplicate webhook
    deliveries won't double-record the Payment row. amount_paid/balance_due
    are recomputed from the captured/settled payment ledger, so partial
    payments accumulate (PARTIAL until balance_due <= 0, then PAID). A PAID
    invoice is never downgraded by a late "processing"/"failed" event.

    Expected body:
        {
            "event": "paid" | "processing" | "failed",
            "amount_cents": int,              # gross amount charged
            "convenience_fee_cents": int,     # our surcharge (0 for ACH)
            "stripe_payment_intent_id": str,
            "stripe_charge_id": str,          # optional, card only
            "method": "card" | "ach",
            "transaction_id": str,            # Stripe session or PI id
        }
    """
    from datetime import date
    from decimal import Decimal

    from django.db import transaction
    from django.db.models import F, Sum

    from payments.models import Payment

    body = request.data
    event = body.get("event")
    if event not in ("paid", "processing", "failed"):
        return Response(
            {"error": "invalid_event", "event": event},
            status=http_status.HTTP_400_BAD_REQUEST,
        )

    pi_id = body.get("stripe_payment_intent_id", "")
    if not pi_id:
        return Response(
            {"error": "stripe_payment_intent_id required"},
            status=http_status.HTTP_400_BAD_REQUEST,
        )

    try:
        invoice = SalesInvoice.objects.select_related("order").get(payment_token=token)
    except SalesInvoice.DoesNotExist:
        raise Http404("invoice not found")

    amount_cents = int(body.get("amount_cents") or 0)
    fee_cents = int(body.get("convenience_fee_cents") or 0)
    amount = Decimal(amount_cents) / Decimal(100)
    convenience_fee = Decimal(fee_cents) / Decimal(100)
    method = body.get("method") or "card"

    with transaction.atomic():
        order = invoice.order

        # No-downgrade guard: Stripe webhook deliveries can arrive out of
        # order (or twice) — a late "processing"/"failed" must never demote
        # an invoice that already reconciled as PAID.
        if invoice.status == SalesInvoice.Status.PAID and event in (
            "processing",
            "failed",
        ):
            return Response({"ok": True, "status": invoice.status})

        if event == "failed":
            invoice.status = SalesInvoice.Status.OVERDUE
            invoice.save(update_fields=["status", "updated_at"])
            return Response({"ok": True, "status": invoice.status})

        if event == "processing":
            # Idempotency — one Payment row per PI. get_or_create (not a
            # filter-then-create check) because two "processing" webhook
            # deliveries for the same PI can both pass a plain existence
            # check before either has inserted; the loser then hit the
            # DB-level uniq_payment_txn constraint as an uncaught
            # IntegrityError (a 500 that also rolled back the invoice status
            # update). get_or_create runs the insert in a savepoint and reads
            # the winner's row on that error, as the "paid" branch does.
            Payment.objects.get_or_create(
                transaction_id=pi_id,
                payment_type=Payment.PaymentType.PAYMENT,
                defaults={
                    "order": order,
                    "invoice": invoice,
                    "payment_method": (
                        Payment.PaymentMethod.ACH
                        if method == "ach"
                        else Payment.PaymentMethod.CREDIT_CARD
                    ),
                    "payment_provider": Payment.PaymentProvider.STRIPE,
                    "amount": amount,
                    "net_amount": amount,
                    "convenience_fee": convenience_fee,
                    "status": Payment.Status.PENDING,
                    "payment_date": None,
                    "company": invoice.company,
                },
            )
            invoice.status = SalesInvoice.Status.PROCESSING
            invoice.save(update_fields=["status", "updated_at"])
            order.stripe_payment_intent_id = pi_id
            order.save(update_fields=["stripe_payment_intent_id", "updated_at"])
            return Response({"ok": True, "status": invoice.status})

        # event == "paid"
        from django.utils import timezone

        now = timezone.now()
        settled_states = (Payment.Status.CAPTURED, Payment.Status.SETTLED)

        # Idempotent on transaction_id — a duplicate webhook delivery finds
        # the existing row instead of double-recording the payment.
        payment, created = Payment.objects.get_or_create(
            transaction_id=pi_id,
            payment_type=Payment.PaymentType.PAYMENT,
            defaults={
                "order": order,
                "invoice": invoice,
                "payment_method": (
                    Payment.PaymentMethod.ACH
                    if method == "ach"
                    else Payment.PaymentMethod.CREDIT_CARD
                ),
                "payment_provider": Payment.PaymentProvider.STRIPE,
                "amount": amount,
                "net_amount": amount,
                "convenience_fee": convenience_fee,
                "status": Payment.Status.CAPTURED,
                "payment_date": now,
                "settled_date": now,
                "company": invoice.company,
            },
        )
        if not created and payment.status not in settled_states:
            payment.status = Payment.Status.CAPTURED
            payment.settled_date = now
            if not payment.payment_date:
                payment.payment_date = now
            payment.save(
                update_fields=["status", "settled_date", "payment_date", "updated_at"]
            )

        # Recompute from the payment ledger rather than trusting this one
        # event — partial payments accumulate; amount_paid is what actually
        # satisfied the invoice (gross amount minus our convenience fee).
        invoice_applied = invoice.payments.filter(status__in=settled_states).aggregate(
            total=Sum(F("amount") - F("convenience_fee"))
        )["total"] or Decimal("0.00")

        invoice.amount_paid = invoice_applied
        invoice.balance_due = invoice.grand_total - invoice_applied
        if invoice.balance_due <= 0:
            invoice.status = SalesInvoice.Status.PAID
            if not invoice.paid_date:
                invoice.paid_date = date.today()
        else:
            invoice.status = SalesInvoice.Status.PARTIAL
            invoice.paid_date = None
        invoice.save(
            update_fields=[
                "status",
                "amount_paid",
                "balance_due",
                "paid_date",
                "updated_at",
            ]
        )

        order_applied = order.payments.filter(status__in=settled_states).aggregate(
            total=Sum(F("amount") - F("convenience_fee"))
        )["total"] or Decimal("0.00")

        order.amount_paid = order_applied
        order.balance_due = order.grand_total - order_applied
        order.payment_status = (
            Order.PaymentStatus.PAID
            if order.balance_due <= 0
            else Order.PaymentStatus.PARTIAL
        )
        order.stripe_payment_intent_id = pi_id
        if (
            order.payment_status == Order.PaymentStatus.PAID
            and order.status == Order.Status.AWAITING_PAYMENT
        ):
            order.status = Order.Status.AWAITING_FULFILLMENT
        order.save(
            update_fields=[
                "payment_status",
                "amount_paid",
                "balance_due",
                "stripe_payment_intent_id",
                "status",
                "updated_at",
            ]
        )

    return Response({"ok": True, "status": invoice.status})


@api_view(["GET"])
@permission_classes([AllowAny])
def sales_invoice_by_token(request, token):
    """Public read of a SalesInvoice via its payment_token.

    Used by the storefront's /pay/<token> page. Returns the narrow
    SalesInvoicePublicSerializer shape — no internal notes, no staff
    timestamps, no PII beyond what the payer already knows. Returns 410
    (Gone) if payment_token_expires_at is set and past, 404 on unknown
    token, 200 with the invoice otherwise.
    """
    try:
        invoice = SalesInvoice.objects.select_related(
            "order", "order__customer", "company"
        ).prefetch_related("order__line_items").get(payment_token=token)
    except SalesInvoice.DoesNotExist:
        raise Http404("invoice not found")

    if (
        invoice.payment_token_expires_at is not None
        and invoice.payment_token_expires_at < timezone.now()
    ):
        return Response(
            {"error": "link_expired", "expired_at": invoice.payment_token_expires_at},
            status=http_status.HTTP_410_GONE,
        )

    return Response(SalesInvoicePublicSerializer(invoice).data)
