from decimal import Decimal

from rest_framework import serializers

from .models import Payment


class PaymentListSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = [
            "id", "payment_number", "order", "payment_method",
            "payment_type", "amount", "currency", "status", "payment_date",
        ]


class PaymentDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class RefundSerializer(serializers.Serializer):
    """Body of POST payments/<id>/refund/."""

    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    reason = serializers.CharField(max_length=255)
    idempotency_key = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
