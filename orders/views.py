from django.db.models import Count
from rest_framework.decorators import api_view
from rest_framework.response import Response

from orders.models import Order
from orders.serializers import OrderSummarySerializer


# --------------------------------------------------------------------------
# Section 1 — Diagnose a Broken System
#
# See INCIDENT_LOG.md for the full investigation narrative. Short version:
# `Order.objects` used to inherit a base manager whose `get_queryset()`
# applied `.select_related("customer").prefetch_related("items")` as a
# blanket default for every model in the app, added years ago specifically
# so views like this one didn't have to think about it. A routine deploy
# refactored that shared base manager (unrelated ticket: fixing an
# over-fetch bug on a totally different model) and dropped the default
# optimisation. This view's code never changed — the query plan it silently
# depended on did.
# --------------------------------------------------------------------------


@api_view(["GET"])
def orders_summary_broken(request):
    """Reproduces the regression: no select_related/prefetch_related, and
    item_count computed with a per-order .count() query.

    For an account with 200 orders this issues:
      1 query for the order list
      + 200 queries (order.customer.name, lazy FK fetch)
      + 200 queries (order.items.count())
    = 401 queries instead of 1.
    """
    orders = Order.objects.all()  # tenant-scoped via TenantScopedManager

    results = []
    for order in orders:
        results.append(
            {
                "id": order.id,
                "customer_name": order.customer.name,  # N+1: lazy FK per row
                "status": order.status,
                "total_amount": str(order.total_amount),
                "item_count": order.items.count(),  # N+1: query per row
                "created_at": order.created_at,
            }
        )
    return Response(results)


@api_view(["GET"])
def orders_summary(request):
    """Fixed version.

    select_related("customer") turns the per-row FK lookup into a SQL
    JOIN done in the same query as the order fetch. annotate(item_count=
    Count("items")) turns 200 separate COUNT queries into a single
    GROUP BY on the joined items table. Net result: 401 queries -> 1.
    """
    orders = (
        Order.objects.select_related("customer")
        .annotate(item_count=Count("items"))
        .order_by("-created_at")
    )
    serializer = OrderSummarySerializer(orders, many=True)
    return Response(serializer.data)
