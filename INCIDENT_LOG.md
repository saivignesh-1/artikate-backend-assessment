# Incident Log — `/api/orders/summary/` Latency Regression

## Summary

| | |
|---|---|
| **Symptom** | `GET /api/orders/summary/` p50 latency went from ~80ms to 30s+ timeouts |
| **Trigger** | A routine deploy. No commit in that deploy touched `orders/views.py`, `orders/serializers.py`, or the URL for this endpoint. |
| **Root cause** | An N+1 query pattern, unmasked by a refactor elsewhere in the codebase that quietly removed a shared, implicit query optimization the view depended on. |
| **Fix** | `select_related("customer")` + `annotate(item_count=Count("items"))` on the queryset; drop the per-row `.count()` call. |
| **Verification** | `assertNumQueries` test asserting a constant query count regardless of result-set size (`orders/tests/test_orders_summary.py`); django-silk before/after profiling. |

## Timeline / Investigation

1. **Report**: on-call gets paged for `/api/orders/summary/` p99 latency alert. Requests that used to return in ~80ms are now timing out at the 30s gateway limit for accounts with a large order history.

2. **First question: what changed?** `git log` on `orders/views.py` for the deploy window: no changes. `git log` on the whole diff for the deploy: several unrelated tickets landed, including a refactor of a shared base `Manager` class used across the `orders`, `billing`, and `support` apps (ticket: "fix over-fetching on `/api/support/tickets/`").

3. **Hypothesis**: the shared base manager used to bake in `.select_related("customer").prefetch_related("items")` as a *default* on every `get_queryset()` call, added years ago as a blanket fix so individual views didn't have to think about it. The refactor (correctly, for its own ticket) made that default per-view and opt-in instead of global, because it was causing *unnecessary* joins on `/api/support/tickets/`, which doesn't need `items` at all. Nobody realized `/api/orders/summary/` was silently relying on that same global default. The view's code never changed; the query plan it had always executed *implicitly* did.

4. **Reproduction**: wrote `orders_summary_broken` — the view logic as it now actually executes post-refactor, with no explicit `select_related`/`prefetch_related`, and `item_count` computed as `order.items.count()` per row (this is what a "plain" call to `order.items.count()` does without the removed default). Confirmed under django-silk: **1 + 2N queries** for N orders (1 for the order list, N for the lazy `order.customer` FK fetch, N for `order.items.count()`). At 200 orders in an account, that's 401 queries per request — the direct cause of the timeout.

5. **Fix**: made the optimization explicit and local to this view instead of resurrecting the removed global default (which would just reintroduce the over-fetching bug the refactor was fixing elsewhere):
   - `.select_related("customer")` — turns N lazy FK lookups into a single SQL JOIN.
   - `.annotate(item_count=Count("items"))` — turns N `COUNT(*)` queries into one `GROUP BY` on the joined `items` table.

6. **Verification**:
   - django-silk: query count drops from 401 to 2 (1 tenant-resolution lookup from `TenantMiddleware` + 1 orders query) for a 200-order account, independent of N.
   - Automated regression guard: `OrdersSummaryQueryCountTests` asserts the query count via `assertNumQueries`, and specifically re-asserts it after *doubling* the dataset size, so a future PR that reintroduces N+1 fails CI immediately instead of surfacing in production again.

## Why this class of bug is dangerous

The view's own code was and remained correct-looking Django ORM usage (`order.customer.name`, `order.items.count()`) — nothing in a code review of `views.py` alone would flag it. The regression was introduced by a change to a *shared dependency* several files away, in service of fixing an unrelated, legitimate bug. This is why the fix here also includes an automated query-count assertion rather than just a one-time manual optimization: the whole point is that this exact failure mode (works today, silently breaks when a shared default changes) is otherwise undetectable until it pages someone.
