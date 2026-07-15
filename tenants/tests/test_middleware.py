import jwt
from django.conf import settings
from django.test import TestCase, override_settings

from orders.models import Customer, Order
from tenants.models import Tenant, get_current_tenant_id, set_current_tenant_id


@override_settings(ALLOWED_HOSTS=["*"])
class TenantMiddlewareTests(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name="Acme", slug="acme")
        self.tenant_b = Tenant.objects.create(name="Globex", slug="globex")

        for tenant, name in [(self.tenant_a, "Alice"), (self.tenant_b, "Bob")]:
            token = set_current_tenant_id(tenant.id)
            customer = Customer.objects.create(tenant=tenant, name=name, email=f"{name}@x.example")
            Order.objects.create(tenant=tenant, customer=customer, total_amount="5.00")
            from tenants.models import reset_current_tenant_id

            reset_current_tenant_id(token)

    def test_subdomain_resolves_tenant_and_scopes_response(self):
        response = self.client.get(
            "/api/orders/summary/", HTTP_HOST="acme.api.example.com"
        )
        self.assertEqual(response.status_code, 200)
        names = {row["customer_name"] for row in response.json()}
        self.assertEqual(names, {"Alice"})

    def test_different_subdomain_sees_only_its_own_tenant(self):
        response = self.client.get(
            "/api/orders/summary/", HTTP_HOST="globex.api.example.com"
        )
        self.assertEqual(response.status_code, 200)
        names = {row["customer_name"] for row in response.json()}
        self.assertEqual(names, {"Bob"})

    def test_jwt_header_resolves_tenant(self):
        token = jwt.encode({"tenant": "acme"}, settings.SECRET_KEY, algorithm="HS256")
        response = self.client.get(
            "/api/orders/summary/",
            HTTP_HOST="api.example.com",
            HTTP_X_TENANT_TOKEN=token,
        )
        self.assertEqual(response.status_code, 200)
        names = {row["customer_name"] for row in response.json()}
        self.assertEqual(names, {"Alice"})

    def test_unknown_tenant_is_rejected(self):
        response = self.client.get(
            "/api/orders/summary/", HTTP_HOST="doesnotexist.api.example.com"
        )
        self.assertEqual(response.status_code, 400)

    def test_context_does_not_leak_to_next_request_on_same_client(self):
        """Simulates two consecutive requests for different tenants on
        what could be the same worker thread. If context leaked, the
        second request would (best case) see stale data, or (worst case)
        silently serve tenant A's data under tenant B's request."""
        r1 = self.client.get("/api/orders/summary/", HTTP_HOST="acme.api.example.com")
        self.assertEqual({row["customer_name"] for row in r1.json()}, {"Alice"})

        r2 = self.client.get("/api/orders/summary/", HTTP_HOST="globex.api.example.com")
        self.assertEqual({row["customer_name"] for row in r2.json()}, {"Bob"})

        # And context is fully clear outside of any request.
        self.assertIsNone(get_current_tenant_id())
