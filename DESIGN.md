# DESIGN.md — Rate-Limited Async Job Queue (Section 2)

## Goal

Send transactional emails via Celery + Redis, capped at 200/min against the
provider, surviving worker crashes and bursts of thousands of enqueues,
without blocking workers via `time.sleep()`.

## Components

- `jobqueue/rate_limiter.py` — Redis-backed token bucket, atomic via a Lua
  script.
- `jobqueue/models.py` — `EmailJob` (durable record + idempotency key),
  `DeadLetterEmail` (terminal failures).
- `jobqueue/tasks.py` — `send_transactional_email`, the Celery task itself.

## Key design decisions and trade-offs

### 1. Token bucket over fixed window

A fixed window ("≤200 sends per calendar minute") allows near-2x bursts at
window boundaries — 200 at `0:59.9`, another 200 at `1:00.1`. A token bucket
refills continuously (`200/60` tokens/sec), so achievable burst is bounded
by bucket *capacity*, not by request timing relative to a clock edge.

**Trade-off**: token bucket is more complex to reason about than "count
per minute" and needs a small Lua script rather than a plain `INCR` +
`EXPIRE`. Accepted this complexity because the fixed-window failure mode is
exactly the kind of thing that looks fine in testing and bites in
production under real traffic patterns.

### 2. Atomicity via Redis Lua script, not a Python-side lock

Multiple Celery workers call `try_acquire()` concurrently. A naive
GET-compute-SET from Python has a race window: two workers can both read
"3 tokens left," both proceed, and the cap is silently violated under load.
Redis executes Lua scripts atomically and single-threaded — the whole
"refill, check, maybe consume" sequence can't be interleaved by another
client. This gets us correctness under real concurrency without a separate
distributed lock (e.g. Redlock), which would add latency and its own
correctness caveats.

**Trade-off**: logic lives in Lua instead of Python, which is harder for
most engineers to read/modify. Kept it small (single script, ~20 lines)
and heavily commented for this reason.

### 3. No `time.sleep()` — defer via `self.retry(countdown=...)`

A worker that sleeps waiting for capacity is a worker that can't pick up
*other* jobs — with a fixed-size worker pool, N sleeping workers directly
removes N/pool_size of total throughput, including for emails that
aren't even rate-limited yet (e.g. a different tenant's low-volume send
queued behind a sleeping worker). Deferring via Celery's own retry/ETA
mechanism hands the worker slot back immediately; the job re-enters the
queue and any free worker can pick it up when capacity should exist.

**Trade-off**: this makes "rate-limit wait" indistinguishable from "retry
after failure" in Celery's monitoring unless you look at the exception
type — mitigated by giving rate-limit deferrals `max_retries=None` (never
counted as a failure) and a separate log/metric path from actual send
failures.

### 4. `acks_late=True` + `reject_on_worker_lost=True`

If a worker is SIGKILL'd mid-task (OOM kill, deploy, spot instance
reclaim), the unacknowledged message is redelivered to another worker
instead of being silently dropped. See ANSWERS.md for the full mechanism.

**Trade-off**: this makes delivery *at-least-once*, not exactly-once. A
task can legitimately run twice for the same logical job (send succeeds,
ack is lost, redelivery reruns the task). This is why idempotency (below)
is not optional — it's the other half of this decision, not a separate
feature.

### 5. Idempotency via a durable `EmailJob` row + status check, not a
   Celery-level dedup

Before doing any provider call, the task loads the `EmailJob` row and
short-circuits if `status == SENT`. The durable row (created *before* the
task is even dispatched, in `enqueue_transactional_email`) means even a
broker outage between "job created" and "task delivered" leaves an
auditable, reconciliable trail — not just a fire-and-forget queue message
that vanishes with the broker.

**Trade-off**: an extra DB write (and read on every task execution)
compared to a stateless task. Accepted this because the durability and
auditability (dashboard of dead-lettered emails, ability to answer "did we
actually try to send X?") are worth a small, well-indexed query per job.

### 6. Dead letters as a separate table, not a status flag alone

`DeadLetterEmail` is a `OneToOne` to `EmailJob`, not just
`EmailJob.status = "dead_lettered"`. This keeps the always-small,
always-actionable "needs a human" table separate from the high-volume
`EmailJob` table, so an ops dashboard or alert can watch one cheap table
instead of filtering a potentially large one on every check.

### 7. Exponential backoff with jitter on send failures (not on
   rate-limit deferrals)

`min(60, 2**attempts) + random.uniform(0, 1)`. Jitter matters here
specifically because a provider blip plausibly fails many in-flight sends
at once — without jitter, all of them would retry in lockstep and hit the
provider again simultaneously the moment it recovers, potentially causing
a second outage. Rate-limit deferrals use the limiter's own precise
`retry_after` instead of backoff, since we know exactly when a token
should be available and guessing would either waste capacity or send
early and get denied again.

### 8. Two independent retry budgets: Celery's own vs. `MAX_SEND_ATTEMPTS`

The task is defined with `max_retries=None` at the Celery level — Celery
will never stop retrying on its own. Instead, `EmailJob.attempts` is our
own counter, and *we* decide to dead-letter at `MAX_SEND_ATTEMPTS = 5`.
This was a deliberate choice over relying on Celery's built-in
`max_retries`: Celery's counter increments for *every* retry, including
rate-limit deferrals, which are not failures and could number in the
hundreds for a job that's simply waiting its turn behind a large burst. A
job shouldn't get dead-lettered because it waited politely.

## What a full load test would additionally cover (not run here)

The 500-job test in `test_tasks.py::BurstAcceptanceTests` proves (a) 500
jobs enqueue with zero collisions and don't block the caller, and (b) the
full pipeline (rate-check → send → mark-sent) is correct end-to-end for a
smaller in-process burst. A true 2,000-request burst against a live
Celery worker pool + real Redis, measuring actual provider-call spacing
over wall-clock time, would be a Locust/k6-style load test run against a
staging environment — out of scope for a unit test suite that needs to
run in CI in under a few seconds.
