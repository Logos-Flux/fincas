from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import status as http_status
from rest_framework.decorators import action
from rest_framework.response import Response

from accounting.posting import NoPostingRule, PostingError
from core.managers import scope_to_company
from core.views import CompanyScopedViewSet

from .models import Payment
from .serializers import PaymentDetailSerializer, PaymentListSerializer, RefundSerializer
from .services import RefundRefused, refund_payment, settle_payment_documents


class PaymentViewSet(CompanyScopedViewSet):
    queryset = Payment.objects.select_related("order")
    filterset_fields = [
        "status", "payment_method", "payment_provider",
        "payment_type", "order", "invoice", "company",
    ]
    search_fields = ["payment_number", "transaction_id", "order__order_number"]
    ordering_fields = ["payment_date", "amount"]
    # refund creates a refund Payment under this one and marks this one
    # refunded once its refunds reach its amount.
    # It posts to the ledger, so it has its own permission (see
    # SalesInvoiceViewSet.record_payment).
    service_action_perms = {"refund": ("view", "payments.refund_payment")}

    @action(detail=True, methods=["post"], url_path="refund")
    def refund(self, request, pk=None):
        """Refund part or all of this payment (R5.02).

        The API side of the invoice page's "Refund": goes through
        ``payments.services.refund_payment`` (one refund row under this
        payment, posted under the company's refund rule; the order's refunded
        amount and payment status follow). It records that the money went
        back; it does not move money at a gateway.

        Body: ``amount`` and ``reason`` (both required), ``idempotency_key``
        (or the ``Idempotency-Key`` header). A retry with the same key
        answers 200 with the refund already recorded.

        Answers ``{"created", "refund", "payment"}``, 201 when recorded.
        Refusals: 400 ``refund_refused`` (amount over what is still
        refundable, or not a settled payment), 400 ``period_closed``, 409
        ``no_posting_rule``, 409 ``payment_conflict`` (the key names another
        refund).
        """
        parent = self.get_object()
        body = RefundSerializer(data=request.data)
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

        conflict = "That idempotency key already names a different refund; nothing was recorded."
        existing = (
            scope_to_company(Payment.objects.all(), request)
            .filter(idempotency_key=key, payment_type=Payment.PaymentType.REFUND)
            .first()
            if key else None
        )
        if existing is not None and not (
            existing.parent_payment_id == parent.pk and existing.amount == data["amount"]
        ):
            return refused("payment_conflict", conflict, http_status.HTTP_409_CONFLICT)
        try:
            refund = refund_payment(
                parent,
                data["amount"],
                reason=data["reason"],
                refunded_by=request.user.get_username(),
                idempotency_key=key,
            )
        except NoPostingRule as exc:
            return refused("no_posting_rule", str(exc), http_status.HTTP_409_CONFLICT)
        except (RefundRefused, PostingError) as exc:
            return refused("refund_refused", str(exc))
        except DjangoValidationError as exc:
            return refused("period_closed", " ".join(exc.messages))
        if refund.parent_payment_id != parent.pk:
            return refused("payment_conflict", conflict, http_status.HTTP_409_CONFLICT)
        parent.refresh_from_db()
        return Response(
            {
                "created": existing is None,
                "refund": PaymentDetailSerializer(refund).data,
                "payment": PaymentDetailSerializer(parent).data,
            },
            status=http_status.HTTP_201_CREATED if existing is None else http_status.HTTP_200_OK,
        )

    def get_serializer_class(self):
        if self.action == "list":
            return PaymentListSerializer
        return PaymentDetailSerializer

    def perform_create(self, serializer):
        # The order (and invoice) are paid by this row: recompute their
        # amount_paid / balance_due / payment status from the settled ledger,
        # as record_payment and the Stripe reconcile do. Before 0.4.4 the API
        # stored the row and left both documents unpaid.
        with transaction.atomic():
            payment = serializer.save()
            settle_payment_documents(payment)

    def perform_update(self, serializer):
        previous_invoice = serializer.instance.invoice if serializer.instance.invoice_id else None
        with transaction.atomic():
            payment = serializer.save()
            moved_off = (
                previous_invoice
                if previous_invoice is not None and previous_invoice.pk != payment.invoice_id
                else None
            )
            settle_payment_documents(payment, previous_invoice=moved_off)

    def update(self, request, *args, **kwargs):
        try:
            return super().update(request, *args, **kwargs)
        except NoPostingRule as exc:
            return Response(
                {"code": "no_posting_rule", "detail": str(exc)},
                status=http_status.HTTP_409_CONFLICT,
            )

    def create(self, request, *args, **kwargs):
        # A settled payment posts to the ledger on save; with no payment
        # DocumentPostingRule that is a refusal the caller can act on (set
        # the rule up), not a 500.
        try:
            return self._create(request, *args, **kwargs)
        except NoPostingRule as exc:
            return Response(
                {"code": "no_posting_rule", "detail": str(exc)},
                status=http_status.HTTP_409_CONFLICT,
            )

    def _create(self, request, *args, **kwargs):
        # Recording a payment twice (F-033): the Idempotency-Key header, or
        # the body's idempotency_key, names the attempt; a retried POST with
        # the same key gets the original Payment with 200 instead of a
        # second row. Mirrors OrderViewSet.create and
        # payments.services.charge_with_idempotency; a blank key always
        # creates (back-compat path).
        body = request.data if hasattr(request.data, "get") else {}
        header_key = (request.headers.get("Idempotency-Key") or "").strip()[:64]
        body_key = str(body.get("idempotency_key") or "").strip()
        key = header_key or body_key
        if not key:
            return self._create_or_existing(request, *args, **kwargs)
        with transaction.atomic():
            existing = (
                scope_to_company(Payment.objects.select_for_update(), request)
                .filter(idempotency_key=key)
                .first()
            )
            if existing is not None:
                return Response(
                    self.get_serializer(existing).data,
                    status=http_status.HTTP_200_OK,
                )
            if header_key and not body_key and isinstance(request.data, dict):
                request.data["idempotency_key"] = header_key
            return self._create_or_existing(request, *args, **kwargs)

    def _create_or_existing(self, request, *args, **kwargs):
        # Two calls for the same payment can race. Callers (a storefront
        # checkout, a webhook relay) derive payment_number from the gateway's
        # payment id and may POST it twice at once (a retry, a second webhook
        # delivery). Both pass the serializer's uniqueness check before either
        # has committed, and the loser's INSERT then hit the unique
        # payment_number (or uniq_payment_txn) as an uncaught IntegrityError,
        # a 500. The loser now gets the row that won, with 200, when that row
        # is the payment it asked to record; a stored row that differs (other
        # order, amount or status) is a 409, never a false "recorded". Once
        # the winner has committed, a repeat is the serializer's 400 as before.
        # The inner atomic() is a savepoint when the idempotency-key path
        # already holds a transaction, so the lookup below runs on a usable
        # connection.
        try:
            with transaction.atomic():
                return super().create(request, *args, **kwargs)
        except IntegrityError:
            body = request.data if hasattr(request.data, "get") else {}
            existing = self._find_existing(body)
            if existing is None:
                raise
            if not self._is_same_payment(existing, body):
                return Response(
                    {
                        "code": "payment_conflict",
                        "detail": (
                            "A different payment already holds this payment_number "
                            "or transaction_id; this one was not recorded."
                        ),
                    },
                    status=http_status.HTTP_409_CONFLICT,
                )
            return Response(
                self.get_serializer(existing).data,
                status=http_status.HTTP_200_OK,
            )

    def _find_existing(self, body):
        """The stored Payment that explains a unique-constraint error.

        Matches what the two constraints key on: ``payment_number``, then
        ``transaction_id`` for a ``payment``-type row (uniq_payment_txn is
        partial: other types and a blank id may repeat). Company-scoped via
        ``get_queryset``, so a company user never sees another tenant's row;
        with no match the IntegrityError is re-raised, not swallowed.
        """
        queryset = self.get_queryset()
        payment_number = str(body.get("payment_number") or "").strip()
        if payment_number:
            existing = queryset.filter(payment_number=payment_number).first()
            if existing is not None:
                return existing
        transaction_id = str(body.get("transaction_id") or "").strip()
        payment_type = body.get("payment_type") or Payment.PaymentType.PAYMENT
        if transaction_id and payment_type == Payment.PaymentType.PAYMENT:
            return queryset.filter(
                transaction_id=transaction_id,
                payment_type=Payment.PaymentType.PAYMENT,
            ).first()
        return None

    @staticmethod
    def _is_same_payment(existing, body):
        """Whether the stored row is the payment this request asked to record.

        The request already passed validation, so these are well-formed. The
        order, amount, type and status must agree (a status left out means
        the model default, pending); invoice and currency only when sent. A
        pending row written by the reconcile webhook is therefore not handed
        back as the answer to a "captured" POST: that payment would be
        reported recorded while nothing was settled.
        """
        try:
            amount = Decimal(str(body.get("amount")))
        except (InvalidOperation, ValueError):
            return False
        if str(existing.order_id) != str(body.get("order")) or existing.amount != amount:
            return False
        if existing.payment_type != (body.get("payment_type") or Payment.PaymentType.PAYMENT):
            return False
        if existing.status != (body.get("status") or Payment.Status.PENDING):
            return False
        if body.get("invoice") and str(existing.invoice_id) != str(body.get("invoice")):
            return False
        if body.get("currency") and existing.currency != body.get("currency"):
            return False
        return True
