from django.db import models

from tenants.models import Tenant, TenantScopedManager, UnscopedManager


class Customer(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="customers")
    name = models.CharField(max_length=255)
    email = models.EmailField()

    objects = TenantScopedManager()
    all_tenants = UnscopedManager()

    def __str__(self):
        return self.name


class Order(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("paid", "Paid"),
        ("shipped", "Shipped"),
        ("cancelled", "Cancelled"),
    ]

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="orders")
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="orders")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    # Default manager is tenant-scoped: Order.objects.all() can NEVER
    # return another tenant's rows, even if the caller has no idea
    # tenancy exists. all_tenants is the explicit, auditable escape
    # hatch for cross-tenant jobs (billing reconciliation, etc).
    objects = TenantScopedManager()
    all_tenants = UnscopedManager()

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "customer"]),
            models.Index(fields=["tenant", "status"]),
        ]

    def __str__(self):
        return f"Order #{self.pk} ({self.tenant_id})"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product_name = models.CharField(max_length=255)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    # OrderItem has no direct tenant FK — it inherits scoping through
    # `order`. It deliberately uses the plain Manager: reaching
    # OrderItem.objects directly without going through a tenant-scoped
    # Order first is a code smell we want visible, not silently patched.
    objects = models.Manager()

    def __str__(self):
        return f"{self.quantity}x {self.product_name}"
