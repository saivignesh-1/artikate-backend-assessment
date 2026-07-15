from django.test import TestCase, override_settings

from orders.models import Customer, Order
from tenants.models import Tenant, reset_current_tenant_id, set_current_tenant_id

ORDER_COUNT = 25


@override_settings(ALLOWED_HOSTS=["*"])
class OrdersSummaryQueryCountTests(TestCase):
    """Reproduces and proves the fix for the incident in INCIDENT_LOG.md.

    assertNumQueries is the automated equivalent of the django-silk
    before/after screenshots: it fails the build if the query count ever
    regresses back to O(n), which is exactly the class of bug that caused
    this incident in the first place (a dependency changed underneath a
    view whose code never changed).
    """

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", slug="acme")
        token = set_current_tenant_id(self.tenant.id)
        try:
            for i in range(ORDER_COUNT):
                customer = Customer.objects.create(
                    tenant=self.tenant, name=f"Customer {i}", email=f"c{i}@acme.example"
                )
                order = Order.objects.create(
                    tenant=self.tenant, customer=customer, total_amount="9.99"
                )
                order.items.create(product_name="Widget", quantity=2, unit_price="4.99")
                order.items.create(product_name="Gadget", quantity=1, unit_price="14.99")
        finally:
            reset_current_tenant_id(token)

    def test_broken_endpoint_issues_on_the_order_of_2n_plus_1_queries(self):
        """Documents the regression: ~1 + N (customer FK) + N (items count)
        queries. This test exists to make the bug concrete and repeatable,
        not as something we want to keep passing forever."""
        with self.assertNumQueries(2 + 2 * ORDER_COUNT):  # +1 is TenantMiddleware's own lookup
            response = self.client.get(
                "/api/orders/summary/broken/", HTTP_HOST="acme.api.example.com"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), ORDER_COUNT)

    def test_fixed_endpoint_issues_a_constant_number_of_queries(self):
        """select_related("customer") + annotate(Count("items")) means the
        query count does NOT grow with the number of orders returned."""
        with self.assertNumQueries(2):  # 1 TenantMiddleware lookup + 1 orders query
            response = self.client.get(
                "/api/orders/summary/", HTTP_HOST="acme.api.example.com"
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), ORDER_COUNT)
        self.assertEqual(data[0]["item_count"], 2)

    def test_fixed_endpoint_query_count_does_not_grow_with_more_orders(self):
        """The real proof: double the data, query count stays flat."""
        token = set_current_tenant_id(self.tenant.id)
        try:
            for i in range(ORDER_COUNT):
                customer = Customer.objects.create(
                    tenant=self.tenant, name=f"Extra {i}", email=f"e{i}@acme.example"
                )
                Order.objects.create(tenant=self.tenant, customer=customer, total_amount="1.00")
        finally:
            reset_current_tenant_id(token)

        with self.assertNumQueries(2):  # stays flat regardless of order count
            response = self.client.get(
                "/api/orders/summary/", HTTP_HOST="acme.api.example.com"
            )
        self.assertEqual(len(response.json()), ORDER_COUNT * 2)
