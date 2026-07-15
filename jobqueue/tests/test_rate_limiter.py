import time

from django.test import TestCase, override_settings

from jobqueue.rate_limiter import TokenBucketRateLimiter


@override_settings(REDIS_URL="redis://localhost:6379/1")  # separate DB index from dev
class TokenBucketRateLimiterTests(TestCase):
    def setUp(self):
        import redis
        from django.conf import settings

        self.redis_client = redis.Redis.from_url(settings.REDIS_URL)
        self.redis_client.flushdb()

    def tearDown(self):
        self.redis_client.flushdb()

    def test_allows_up_to_capacity_immediately(self):
        limiter = TokenBucketRateLimiter(
            key="test:burst", capacity=10, per_minute=600, redis_client=self.redis_client
        )
        results = [limiter.try_acquire()[0] for _ in range(10)]
        self.assertTrue(all(results))

    def test_denies_once_capacity_exhausted(self):
        limiter = TokenBucketRateLimiter(
            key="test:exhaust", capacity=5, per_minute=60, redis_client=self.redis_client
        )
        for _ in range(5):
            allowed, _ = limiter.try_acquire()
            self.assertTrue(allowed)

        allowed, retry_after = limiter.try_acquire()
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)

    def test_refills_over_time(self):
        limiter = TokenBucketRateLimiter(
            key="test:refill", capacity=2, per_minute=120, redis_client=self.redis_client
        )
        # Exhaust the bucket (2 tokens, refill 2/sec).
        self.assertTrue(limiter.try_acquire()[0])
        self.assertTrue(limiter.try_acquire()[0])
        allowed, _ = limiter.try_acquire()
        self.assertFalse(allowed)

        time.sleep(0.6)  # ~1.2 tokens should have refilled
        allowed, _ = limiter.try_acquire()
        self.assertTrue(allowed)

    def test_concurrent_acquisitions_never_exceed_capacity(self):
        """The property that actually matters: no race condition allows
        more than `capacity` tokens to be handed out for a burst that
        arrives faster than the refill rate, even under real concurrency."""
        import threading

        limiter_key = "test:concurrent"
        capacity = 50
        allowed_count = []
        lock = threading.Lock()

        def worker():
            limiter = TokenBucketRateLimiter(
                key=limiter_key, capacity=capacity, per_minute=60, redis_client=self.redis_client
            )
            allowed, _ = limiter.try_acquire()
            if allowed:
                with lock:
                    allowed_count.append(1)

        threads = [threading.Thread(target=worker) for _ in range(200)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(allowed_count), capacity)
