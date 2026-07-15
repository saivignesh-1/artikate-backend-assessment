# ANSWERS.md

## Section 2 — What happens if a worker receives SIGKILL mid-task?

With the defaults (`task_acks_late=False`, which is Celery's out-of-the-box
setting), a worker acknowledges a message **as soon as it's received**,
before execution starts. If that worker is then SIGKILL'd while running the
task — OOM killer, `docker stop -t 0`, a spot instance reclaimed, a bad
deploy — the message is already acked and gone from the broker. The task
simply vanishes: no error, no log, no retry. The email that job represented
never gets sent, and nothing downstream knows it didn't.

This project sets `CELERY_TASK_ACKS_LATE = True`. With `acks_late`, the
worker acks the message **after** the task finishes (success or a handled
failure) — not on receipt. If the worker dies mid-execution, the broker
never received an ack, so (depending on broker: for Redis, once the
consumer's connection drops) the message becomes visible again and gets
redelivered to another worker.

`CELERY_TASK_REJECT_ON_WORKER_LOST = True` closes a related gap: if Celery's
own supervisor detects the worker process died (rather than just the
connection dropping), it explicitly requeues the task rather than leaving
it in limbo.

**The cost of this correctness**: `acks_late` turns delivery from
"at-most-once" into "at-least-once." The exact task that got SIGKILL'd
might have already completed the side effect (the email actually sent)
one instruction before the kill signal arrived, and will now run again on
redelivery. Celery cannot know which happened. This is precisely why
`send_transactional_email` checks `job.status == EmailJob.STATUS_SENT` and
no-ops before doing any provider call — the *task* is allowed to run
twice; the *email* is not allowed to send twice. Idempotency at the
application level is the deliberate trade for durability at the broker
level; `acks_late` alone, without that check, would occasionally
double-send instead of occasionally no-op-ing.

One more subtlety: `worker_prefetch_multiplier = 1` (also set here) matters
in combination with `acks_late`. With the default prefetch of 4, a worker
holds several unacked messages at once; if it dies, *all* of them get
redelivered, not just the one in flight — including tasks that hadn't even
started yet, which is wasted redelivery churn but not incorrect. Setting
prefetch to 1 keeps the blast radius of a crash to the single task actually
executing.

---

## Section 3 — Why do thread-locals break under async Django?

`threading.local()` stores one value per **OS thread**. That model matches
Django's traditional deployment: a synchronous WSGI worker pulls one
request off the queue, handles it start-to-finish on its own thread, then
picks up the next request on that same thread. The tenant bound at the
start of the request is guaranteed to still be the tenant at the end,
because nothing else touches that thread in between.

Async Django breaks this assumption in two distinct ways:

1. **A single OS thread can interleave multiple logical requests.**
   Under ASGI, many concurrent requests are handled as separate `asyncio`
   Tasks multiplexed onto a small number of OS threads (often just one,
   the event loop thread). An `await` inside a view — awaiting the DB, an
   external HTTP call, anything — is a point where the event loop can
   switch to running a *different* request's code on that same thread.
   If tenant context lived in `threading.local()`, request B's code could
   run on the same thread while request A is suspended at an `await`, and
   read request A's tenant. Two requests would appear to share one
   thread-local slot despite being logically unrelated and concurrent.

2. **The reverse also happens: one logical request can span multiple
   threads.** Django's `sync_to_async`/`async_to_sync` bridges (used
   whenever async code calls into the still-mostly-sync ORM) can run the
   sync portion of a request on a *different* thread than the one that
   started it, via a thread pool executor. A thread-local set at the start
   of request handling on thread 1 is simply invisible on thread 2 — the
   tenant-scoped `Manager` would see nothing bound and either fail closed
   (if we're lucky and it fails loudly) or, worse, silently fall through
   to some other default.

`contextvars.ContextVar` fixes both problems because Python's `asyncio`
propagates context **per-Task**, not per-thread: each `await`-able task
gets its own copy-on-write view of every `ContextVar`, so interleaved
tasks on the same OS thread never see each other's values (fixes case 1).
Django's `sync_to_async`/`async_to_sync` explicitly copy the current
`contextvars.Context` across the thread-pool boundary as part of making
that bridge correct (fixes case 2) — this is the actual documented reason
Django's own async internals rely on `contextvars` rather than
thread-locals for anything request-scoped.

The remaining risk with `ContextVar` is forgetting to reset it: unlike a
thread-local, which naturally "resets" simply because the next request on
that thread calls `set()` again before reading, a leaked `ContextVar`
value can in principle survive into whatever reuses that task/thread next
if nothing ever calls `.reset(token)`. `TenantMiddleware.__call__` handles
this with a `try/finally` around `get_response()`, so the context var is
always cleared at the end of the request regardless of whether the view
raised — see `tenants/middleware.py`.

---

## Section 4 — Architecture Review (2 of 3)

### Django Admin performance at scale

Django Admin's default `ModelAdmin.get_queryset()` is `Model.objects.all()`
with no `select_related`/`prefetch_related` applied for you, and
`list_display` happily accepts fields that traverse relations (or, worse,
`ModelAdmin` methods that do their own query per row). At small table
sizes this is invisible; the failure mode is specifically about scale.

The two mechanisms that actually bite: **(1) FK/relation columns in
`list_display`.** Any callable or `__`-lookup that touches a related
object triggers a query per row rendered — the exact N+1 shape from
Section 1, just triggered by Admin's own rendering instead of a
hand-written view. The fix is the same: override `get_queryset()` on the
`ModelAdmin` to add explicit `select_related`/`prefetch_related` for
whatever `list_display` actually needs, rather than relying on Admin's
default. **(2) `search_fields` and `list_filter` on non-indexed or
FK-traversing columns.** `search_fields = ["customer__email"]` compiles to
a `LIKE` join across tables on every keystroke of the admin search box;
without an index on the relevant column (and often a `LIKE '%...%'`
pattern that can't use a standard B-tree index at all), this becomes a
full table scan that gets slower linearly with table size, on the single
most frequently hit page in Admin. `list_filter` on high-cardinality
FK fields has a related but distinct cost: Admin renders the *full* set of
distinct filter values as a sidebar, meaning a `list_filter` on `customer`
in a table with 500,000 customers issues (and renders) a query for
500,000 filter options.

At real scale, the practical mitigations are: override `get_queryset` with
explicit relation-loading, restrict `list_filter` to low-cardinality
fields (or replace it with a custom `SimpleListFilter` that doesn't
enumerate every value), add explicit DB indexes for anything sitting in
`search_fields`, and set `list_max_show_all`/pagination + `show_full_result_count
= False` (this last one specifically because Admin's default pagination
footer runs a `COUNT(*)` over the *entire filtered queryset* on every page
load to render "1-100 of 384,201 results," which is itself a full-table
scan-adjacent cost paid on every single Admin list view regardless of
which page you're looking at).

### Offset vs. cursor pagination

Offset pagination (`LIMIT 20 OFFSET 4000`) asks the database to walk past
and discard the first 4,000 matching rows on every request for page 201 —
the further into the result set a client pages, the more work each
subsequent page costs, even though the client only wants 20 rows. This is
`O(offset)` per page, not `O(page_size)`. It also has a correctness
problem independent of performance: if a row is inserted or deleted ahead
of the current offset between page loads (a very ordinary occurrence for,
say, an order list sorted by `created_at DESC` while new orders keep
arriving), the offset shifts under the client — rows get skipped entirely
or shown twice across consecutive page requests, without either page
individually looking wrong.

Cursor pagination replaces "skip N rows" with "give me rows after the one
I last saw" — typically `WHERE (created_at, id) < (last_seen_created_at,
last_seen_id) ORDER BY created_at DESC, id DESC LIMIT 20`, using a
composite cursor of a sort column plus the primary key to guarantee a
total order even when the sort column has duplicate values. Given an
index on `(created_at, id)`, this is a bounded index seek regardless of
how deep into the result set the cursor is — page 4,000 costs the same as
page 1. It also sidesteps the skip/duplicate problem: a new row inserted
after the cursor position simply doesn't affect a query that's explicitly
bounded by the cursor value, rather than by position.

The trade-off is real, not just a strictly-better swap: cursor pagination
cannot jump to an arbitrary page number ("go to page 50") since the cursor
only encodes a position relative to the *previous* page, not an absolute
offset — which is why it fits infinite-scroll/"load more" UIs naturally
and fits numbered-page-link UIs poorly. It also requires the sort to be
over a column (or column tuple) that's stably ordered and indexed;
retrofitting it onto an endpoint currently sorted by a mutable, non-unique
field needs a schema/index change, not just a query change.
