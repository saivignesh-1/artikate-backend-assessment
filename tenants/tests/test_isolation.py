from django.test import TestCase

from orders.models import Customer, Order
from tenants.models import (
    Tenant,
    TenantMissingError,
    get_current_tenant_id,
    reset_current_tenant_id,
    set_current_tenant_id,
)


class TenantScopedManagerTests(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name="Acme", slug="acme")
        self.tenant_b = Tenant.objects.create(name="Globex", slug="globex")

        token = set_current_tenant_id(self.tenant_a.id)
        self.customer_a = Customer.objects.create(
            tenant=self.tenant_a, name="Alice", email="alice@acme.example"
        )
        self.order_a = Order.objects.create(
            tenant=self.tenant_a, customer=self.customer_a, total_amount="10.00"
        )
        reset_current_tenant_id(token)

        token = set_current_tenant_id(self.tenant_b.id)
        self.customer_b = Customer.objects.create(
            tenant=self.tenant_b, name="Bob", email="bob@globex.example"
        )
        self.order_b = Order.objects.create(
            tenant=self.tenant_b, customer=self.customer_b, total_amount="20.00"
        )
        reset_current_tenant_id(token)

    def test_default_manager_only_returns_active_tenant_rows(self):
        token = set_current_tenant_id(self.tenant_a.id)
        try:
            orders = list(Order.objects.all())
        finally:
            reset_current_tenant_id(token)

        self.assertEqual(orders, [self.order_a])

    def test_switching_tenant_context_switches_visible_rows(self):
        token = set_current_tenant_id(self.tenant_b.id)
        try:
            orders = list(Order.objects.all())
        finally:
            reset_current_tenant_id(token)

        self.assertEqual(orders, [self.order_b])

    def test_get_across_tenants_raises_does_not_exist_not_permission_error(self):
        """A tenant-A caller trying Order.objects.get(pk=order_b.pk) should
        see a plain DoesNotExist -- exactly as if the row weren't there --
        never the row itself and never a stack trace revealing it exists."""
        token = set_current_tenant_id(self.tenant_a.id)
        try:
            with self.assertRaises(Order.DoesNotExist):
                Order.objects.get(pk=self.order_b.pk)
        finally:
            reset_current_tenant_id(token)

    def test_filter_cannot_be_used_to_escape_tenant_scope(self):
        """Even an filter with no tenant-related predicate at all must stay
        scoped -- the scoping is applied in get_queryset(), before any
        .filter() the caller adds, so there is no filter combination that
        broadens it back out."""
        token = set_current_tenant_id(self.tenant_a.id)
        try:
            orders = list(Order.objects.filter(total_amount__gte="0.00"))
        finally:
            reset_current_tenant_id(token)

        self.assertEqual(orders, [self.order_a])

    def test_no_tenant_bound_raises_instead_of_returning_everything(self):
        self.assertIsNone(get_current_tenant_id())
        with self.assertRaises(TenantMissingError):
            list(Order.objects.all())

    def test_unscoped_manager_is_explicit_escape_hatch(self):
        """The only way to see both tenants' rows is to explicitly opt in
        via all_tenants -- there's no accidental path to this."""
        orders = set(Order.all_tenants.all())
        self.assertEqual(orders, {self.order_a, self.order_b})

    def test_context_is_not_leaked_between_separate_bindings(self):
        token = set_current_tenant_id(self.tenant_a.id)
        reset_current_tenant_id(token)
        self.assertIsNone(get_current_tenant_id())
