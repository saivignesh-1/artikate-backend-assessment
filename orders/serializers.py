from rest_framework import serializers

from orders.models import Order, OrderItem


class OrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = ["id", "product_name", "quantity", "unit_price"]


class OrderSummarySerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name")
    item_count = serializers.IntegerField()  # annotated in the fixed queryset

    class Meta:
        model = Order
        fields = ["id", "customer_name", "status", "total_amount", "item_count", "created_at"]
