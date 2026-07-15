# Artikate Studio — Backend Technical Assessment

Django backend covering four required sections plus an optional recording.
See `INCIDENT_LOG.md`, `DESIGN.md`, and `ANSWERS.md` for the written
deliverables referenced below.

## Project layout

```
config/       settings, root urls, celery app
tenants/      Section 3 — Tenant model, TenantScopedManager, TenantMiddleware
orders/       Section 1 — Order/Customer/OrderItem models, broken + fixed summary views
jobqueue/     Section 2 — token-bucket rate limiter, EmailJob/DeadLetterEmail, Celery task
```

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

# Redis is required (rate limiter + Celery broker/result backend)
redis-server --daemonize yes

python3 manage.py migrate
python3 manage.py createsuperuser   # optional, for /admin/
python3 manage.py runserver
```

To run a worker (needed for real, non-test execution of Section 2):

```bash
celery -A config worker -l info -Q emails
```

## Running the tests

```bash
python3 manage.py test
```

27 tests across the three apps, no mocked-out assertions of the actual
behavior under test:

- **`tenants/tests/`** (12 tests) — proves `TenantScopedManager` cannot be
  bypassed via `.filter()`, `.get()`, or by omission; proves subdomain and
  JWT tenant resolution in `TenantMiddleware`; proves context doesn't leak
  across consecutive requests.
- **`orders/tests/`** (3 tests) — `assertNumQueries` proof that the broken
  endpoint issues `O(n)` queries and the fixed endpoint issues a constant
  number regardless of dataset size (see `INCIDENT_LOG.md`).
- **`jobqueue/tests/`** (12 tests) — token bucket correctness under real
  concurrency (`threading`), task idempotency under simulated redelivery,
  retry-then-dead-letter behavior, and the required 500-job burst test.

## Section 1 — comparing broken vs. fixed live

Both endpoints are routed so you can diff them directly:

- `GET /api/orders/summary/broken/` — the regression, reproduced
- `GET /api/orders/summary/` — the fix

Both require a resolved tenant (see `tenants/middleware.py`) — easiest way
to hit them locally is via the `X-Tenant-Token` header (a JWT with a
`tenant` claim) or an `Host: <slug>.api.example.com` header, after
creating a `Tenant` row via `/admin/` or the shell. With `SILKY_PYTHON_PROFILER`
enabled (default outside tests), `/silk/` shows the query count/time diff
between the two directly.

## Section 4

Two of the three prompts are answered in `ANSWERS.md` (Django Admin at
scale; offset vs. cursor pagination). File upload security was the one
left unanswered per the "pick 2 of 3" instruction.

## Optional — Loom recording

Not included in this repo; the task calls for a screen recording, which
isn't something producible here. Section 2's tests (`jobqueue/tests/test_tasks.py::BurstAcceptanceTests`)
are the scripted equivalent of what that recording would demonstrate live.
