from django.contrib import admin

from orders.models import Customer, Order, OrderItem


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    # Cross-tenant admin view intentionally uses the unscoped manager --
    # see Section 4 write-up (Django Admin at scale) for why this needs
    # get_queryset() overridden rather than relying on `objects`.
    list_display = ("id", "tenant", "customer", "status", "total_amount", "created_at")
    list_filter = ("status", "tenant")
    inlines = [OrderItemInline]

    def get_queryset(self, request):
        return Order.all_tenants.select_related("tenant", "customer")


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("id", "tenant", "name", "email")

    def get_queryset(self, request):
        return Customer.all_tenants.select_related("tenant")
