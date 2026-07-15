import contextvars

from django.db import models

# --------------------------------------------------------------------------
# Tenant context storage.
#
# We use a ContextVar rather than `threading.local()`. threading.local()
# is bound to an OS thread. Under Django's async views (and under any WSGI
# server that reuses worker threads across requests, e.g. gunicorn sync
# workers with keep-alive reuse), a thread-local can leak tenant context
# from one request into another, or fail to be visible at all if the
# async view hops event-loop tasks / threads via sync_to_async.
#
# ContextVar is task-aware under asyncio: each `await`-able task gets its
# own copy-on-write view of the var, and it is also thread-safe for sync
# code, so the same primitive works for both WSGI and ASGI deployments.
# See ANSWERS.md (Section 3) for the full failure-mode writeup.
# --------------------------------------------------------------------------
_current_tenant_id: "contextvars.ContextVar[int | None]" = contextvars.ContextVar(
    "current_tenant_id", default=None
)


def set_current_tenant_id(tenant_id):
    """Bind the active tenant for the current request/context. Returns a
    Token that MUST be passed to reset_current_tenant_id() when the
    request finishes, to avoid leaking context into whatever reuses this
    task/thread next."""
    return _current_tenant_id.set(tenant_id)


def reset_current_tenant_id(token):
    _current_tenant_id.reset(token)


def get_current_tenant_id():
    return _current_tenant_id.get()


class TenantMissingError(Exception):
    """Raised when a tenant-scoped query is attempted with no tenant bound
    to the current context. Failing loudly here is intentional: silently
    returning an unscoped queryset would be the exact data leak this
    section exists to prevent."""


class Tenant(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.slug


class TenantScopedManager(models.Manager):
    """A Manager that transparently filters every queryset to the tenant
    bound in the current context (see set_current_tenant_id above).

    Design goal: a developer who writes `Order.objects.all()` or
    `Order.objects.filter(status="paid")` with NO knowledge of tenancy
    must still only ever see rows belonging to the active tenant. The
    scoping must not be something a developer can forget to add — it has
    to be baked into `get_queryset()`, which every Manager method
    (all/filter/get/count/...) ultimately calls.
    """

    def get_queryset(self):
        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            # Fail closed, not open. An unscoped query in a multi-tenant
            # system is a data leak waiting to happen; raising here turns
            # a silent leak into a loud, immediate bug report.
            raise TenantMissingError(
                "No tenant bound to the current context. Did the "
                "TenantMiddleware run, or are you calling this outside "
                "a request (e.g. a management command / Celery task) "
                "without calling set_current_tenant_id() first?"
            )
        return super().get_queryset().filter(tenant_id=tenant_id)


class UnscopedManager(models.Manager):
    """Explicit escape hatch for tenant-scoped models, e.g.
    `Order.all_tenants.all()` for admin/cross-tenant reporting jobs.
    The point isn't that cross-tenant access is impossible — it's that
    it can never happen *by accident* through the default manager."""

    pass
