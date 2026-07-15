"""
Token-bucket rate limiter backed by Redis.

Why a Lua script instead of GET/compute/SET from Python:
Multiple Celery workers hit this limiter concurrently. A naive
read-modify-write from Python has a race window between the GET and the
SET where two workers can both read "5 tokens left", both decide to
proceed, and both consume a token — silently blowing the 200/min cap
under load. Redis executes Lua scripts atomically (single-threaded, no
other command interleaves), so the whole "refill, check, maybe consume"
sequence is race-free without needing a separate distributed lock.

Why token bucket instead of a fixed window counter:
A fixed window ("max 200 sends per calendar minute") allows up to 2x the
intended rate at window boundaries (200 at 0:59, another 200 at 1:00 =
400 in 2 seconds). A token bucket refills continuously, so the achievable
burst is bounded by the bucket capacity, not by request timing relative
to a clock boundary.

Why no time.sleep(): this limiter is used from inside a Celery task. A
worker that sleeps is a worker that isn't picking up other jobs; with a
fixed-size worker pool, N sleeping workers is N/pool_size of your
throughput gone. Instead, when the bucket is empty we return a
`retry_after` and the caller re-queues itself via `self.retry(countdown=
retry_after)`, handing the worker slot back to the pool immediately.
"""
import time

import redis
from django.conf import settings

_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])  -- tokens per second
local now = tonumber(ARGV[3])
local requested = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

local bucket = redis.call("HMGET", key, "tokens", "last_refill")
local tokens = tonumber(bucket[1])
local last_refill = tonumber(bucket[2])

if tokens == nil then
    tokens = capacity
    last_refill = now
end

local elapsed = math.max(0, now - last_refill)
tokens = math.min(capacity, tokens + elapsed * refill_rate)

local allowed = 0
local retry_after = 0

if tokens >= requested then
    tokens = tokens - requested
    allowed = 1
else
    local deficit = requested - tokens
    retry_after = deficit / refill_rate
end

redis.call("HMSET", key, "tokens", tostring(tokens), "last_refill", tostring(now))
redis.call("EXPIRE", key, ttl)

return {allowed, tostring(retry_after), tostring(tokens)}
"""


class RateLimitExceeded(Exception):
    def __init__(self, retry_after):
        self.retry_after = retry_after
        super().__init__(f"Rate limit exceeded, retry after {retry_after:.3f}s")


class TokenBucketRateLimiter:
    """A named, shared, Redis-backed token bucket.

    One bucket per limiter key (e.g. "email:global" for the whole
    account's transactional-email cap, or "email:tenant:42" if we ever
    need per-tenant caps on top of the global one).
    """

    def __init__(self, key, capacity, per_minute, redis_client=None, ttl=120):
        self.key = f"ratelimit:{key}"
        self.capacity = capacity
        self.refill_rate = per_minute / 60.0  # tokens/sec
        self.ttl = ttl
        self._redis = redis_client or redis.Redis.from_url(settings.REDIS_URL)
        self._script = self._redis.register_script(_TOKEN_BUCKET_LUA)

    def try_acquire(self, tokens=1):
        """Returns (allowed: bool, retry_after_seconds: float)."""
        now = time.time()
        allowed, retry_after, _remaining = self._script(
            keys=[self.key],
            args=[self.capacity, self.refill_rate, now, tokens, self.ttl],
        )
        return bool(int(allowed)), float(retry_after)

    def acquire_or_raise(self, tokens=1):
        allowed, retry_after = self.try_acquire(tokens)
        if not allowed:
            raise RateLimitExceeded(retry_after)


def get_email_rate_limiter():
    return TokenBucketRateLimiter(
        key="email:global",
        capacity=settings.EMAIL_RATE_LIMIT_PER_MINUTE,
        per_minute=settings.EMAIL_RATE_LIMIT_PER_MINUTE,
    )
