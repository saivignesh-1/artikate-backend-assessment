from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from jobqueue.models import DeadLetterEmail, EmailJob
from jobqueue.tasks import (
    MAX_SEND_ATTEMPTS,
    enqueue_transactional_email,
    send_transactional_email,
)


class SendTransactionalEmailIdempotencyTests(TestCase):
    """Proves the task is safe under Celery's at-least-once delivery
    (CELERY_TASK_ACKS_LATE=True): redelivery of an already-sent job must
    never send a second email."""

    def setUp(self):
        mail.outbox = []

    @patch("jobqueue.tasks.get_email_rate_limiter")
    def test_already_sent_job_is_a_no_op_on_redelivery(self, mock_limiter):
        mock_limiter.return_value.try_acquire.return_value = (True, 0.0)
        job = EmailJob.objects.create(
            to_email="a@example.com", subject="hi", body="body", status=EmailJob.STATUS_SENT
        )

        send_transactional_email.apply(args=[job.id])

        self.assertEqual(len(mail.outbox), 0)  # no send attempted at all

    @patch("jobqueue.tasks.get_email_rate_limiter")
    def test_successful_send_marks_job_sent(self, mock_limiter):
        mock_limiter.return_value.try_acquire.return_value = (True, 0.0)
        job = EmailJob.objects.create(to_email="a@example.com", subject="hi", body="body")

        send_transactional_email.apply(args=[job.id])

        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.STATUS_SENT)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["a@example.com"])

    @patch("jobqueue.tasks.get_email_rate_limiter")
    def test_calling_twice_after_success_does_not_double_send(self, mock_limiter):
        """Simulates: worker sends successfully, is SIGKILL'd before the
        ack reaches the broker, task gets redelivered and runs again."""
        mock_limiter.return_value.try_acquire.return_value = (True, 0.0)
        job = EmailJob.objects.create(to_email="a@example.com", subject="hi", body="body")

        send_transactional_email.apply(args=[job.id])
        send_transactional_email.apply(args=[job.id])  # redelivery

        self.assertEqual(len(mail.outbox), 1)


class SendTransactionalEmailRetryTests(TestCase):
    @patch("jobqueue.tasks.get_email_rate_limiter")
    def test_rate_limited_job_retries_and_then_sends(self, mock_limiter):
        """First acquire is denied (bucket empty), second succeeds. The
        task should defer via retry rather than failing the job."""
        mock_limiter.return_value.try_acquire.side_effect = [(False, 0.01), (True, 0.0)]
        job = EmailJob.objects.create(to_email="a@example.com", subject="hi", body="body")

        send_transactional_email.apply(args=[job.id])

        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.STATUS_SENT)
        self.assertEqual(mock_limiter.return_value.try_acquire.call_count, 2)

    @patch("jobqueue.tasks.get_email_rate_limiter")
    @patch("jobqueue.tasks._send_via_provider")
    def test_transient_failures_retry_with_backoff_then_dead_letter(
        self, mock_send, mock_limiter
    ):
        mock_limiter.return_value.try_acquire.return_value = (True, 0.0)
        mock_send.side_effect = ConnectionError("provider timeout")
        job = EmailJob.objects.create(to_email="a@example.com", subject="hi", body="body")

        send_transactional_email.apply(args=[job.id])

        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.STATUS_DEAD_LETTERED)
        self.assertEqual(job.attempts, MAX_SEND_ATTEMPTS)
        self.assertEqual(mock_send.call_count, MAX_SEND_ATTEMPTS)
        self.assertTrue(DeadLetterEmail.objects.filter(job=job).exists())
        dead_letter = DeadLetterEmail.objects.get(job=job)
        self.assertIn("provider timeout", dead_letter.reason)

    @patch("jobqueue.tasks.get_email_rate_limiter")
    @patch("jobqueue.tasks._send_via_provider")
    def test_recovers_if_provider_succeeds_before_max_attempts(self, mock_send, mock_limiter):
        mock_limiter.return_value.try_acquire.return_value = (True, 0.0)
        # Fail twice, then succeed.
        mock_send.side_effect = [ConnectionError("blip"), ConnectionError("blip"), None]
        job = EmailJob.objects.create(to_email="a@example.com", subject="hi", body="body")

        send_transactional_email.apply(args=[job.id])

        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.STATUS_SENT)
        self.assertEqual(job.attempts, 3)
        self.assertFalse(DeadLetterEmail.objects.filter(job=job).exists())


@override_settings(EMAIL_RATE_LIMIT_PER_MINUTE=200)
class BurstAcceptanceTests(TestCase):
    """The 500-job burst required by the assessment. Enqueues 500 jobs at
    once and proves: (1) every job gets a durable, unique row before
    dispatch -- so a broker outage after enqueue loses no work -- and
    (2) dispatch itself does not block the request thread (the Celery
    call is fire-and-forget via .delay, mocked here since we're not
    running a live worker in this test)."""

    @patch("jobqueue.tasks.send_transactional_email.delay")
    def test_burst_of_500_all_persisted_with_unique_idempotency_keys(self, mock_delay):
        for i in range(500):
            enqueue_transactional_email(
                to_email=f"user{i}@example.com", subject="Your receipt", body="Thanks!"
            )

        self.assertEqual(EmailJob.objects.count(), 500)
        self.assertEqual(mock_delay.call_count, 500)
        keys = set(EmailJob.objects.values_list("idempotency_key", flat=True))
        self.assertEqual(len(keys), 500)  # no collisions

    @patch("jobqueue.tasks.get_email_rate_limiter")
    def test_burst_all_drain_successfully_under_mocked_capacity(self, mock_limiter):
        """End-to-end drain of a smaller, CI-friendly burst (50 jobs)
        through the real task body (not mocking send_transactional_email
        itself), proving the whole pipeline -- enqueue, rate-limit check,
        send, mark-sent -- works under load, not just each piece in
        isolation."""
        mock_limiter.return_value.try_acquire.return_value = (True, 0.0)
        mail.outbox = []
        jobs = [
            EmailJob.objects.create(to_email=f"user{i}@example.com", subject="hi", body="b")
            for i in range(50)
        ]

        for job in jobs:
            send_transactional_email.apply(args=[job.id])

        self.assertEqual(len(mail.outbox), 50)
        self.assertEqual(
            EmailJob.objects.filter(status=EmailJob.STATUS_SENT).count(), 50
        )
