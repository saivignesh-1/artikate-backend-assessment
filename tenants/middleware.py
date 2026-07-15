import jwt
from django.conf import settings
from django.http import JsonResponse

from tenants.models import Tenant, reset_current_tenant_id, set_current_tenant_id


class TenantMiddleware:
    """Resolves the active tenant for every request and binds it via
    set_current_tenant_id() so TenantScopedManager can pick it up.

    Resolution order:
      1. `X-Tenant-Token` header containing a signed JWT with a `tenant`
         claim (service-to-service / mobile clients).
      2. Subdomain, e.g. `acme.api.example.com` -> slug "acme"
         (browser-based tenant apps).

    Whichever path resolves the tenant, we ALWAYS reset the context var
    in a `finally` block. Without this, under a threaded WSGI server the
    tenant bound for request N could still be set when the same worker
    thread picks up request N+1 for a *different* tenant, before that
    request's middleware runs (e.g. if a downstream middleware or signal
    handler queries the DB before TenantMiddleware re-sets it). Cleaning
    up unconditionally removes that window entirely.
    """

    # Paths that must NOT be tenant-scoped: Django admin (staff work
    # across tenants), the silk profiler UI, and static assets. Everything
    # else is treated as tenant-scoped API surface.
    EXEMPT_PREFIXES = ("/admin", "/silk", "/static")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(self.EXEMPT_PREFIXES):
            return self.get_response(request)

        tenant = self._resolve_tenant(request)
        if tenant is None:
            return JsonResponse({"detail": "Unknown or missing tenant."}, status=400)
        if not tenant.is_active:
            return JsonResponse({"detail": "Tenant is not active."}, status=403)

        token = set_current_tenant_id(tenant.id)
        request.tenant = tenant
        try:
            response = self.get_response(request)
        finally:
            reset_current_tenant_id(token)
        return response

    def _resolve_tenant(self, request):
        jwt_tenant = self._tenant_from_jwt(request)
        if jwt_tenant is not None:
            return jwt_tenant
        return self._tenant_from_subdomain(request)

    def _tenant_from_jwt(self, request):
        auth_header = request.headers.get("X-Tenant-Token")
        if not auth_header:
            return None
        try:
            payload = jwt.decode(
                auth_header, settings.SECRET_KEY, algorithms=["HS256"]
            )
        except jwt.InvalidTokenError:
            return None
        slug = payload.get("tenant")
        if not slug:
            return None
        return Tenant.objects.filter(slug=slug).first()

    def _tenant_from_subdomain(self, request):
        host = request.get_host().split(":")[0]
        parts = host.split(".")
        # Expect e.g. "acme.api.example.com" -> subdomain "acme".
        # Bare domains / localhost have no tenant subdomain.
        if len(parts) < 3:
            return None
        slug = parts[0]
        if slug in ("www", "api"):
            return None
        return Tenant.objects.filter(slug=slug).first()
