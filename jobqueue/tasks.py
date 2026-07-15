import logging
import random

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction

from jobqueue.models import DeadLetterEmail, EmailJob
from jobqueue.rate_limiter import get_email_rate_limiter

logger = logging.getLogger(__name__)

MAX_SEND_ATTEMPTS = 5


class TransientSendError(Exception):
    """Raised by _send_via_provider to simulate a retryable failure
    (timeout, 5xx from the email provider, connection reset, etc)."""


def enqueue_transactional_email(to_email, subject, body):
    """Public entry point: create the durable job row first, then hand off
    to Celery. Creating the row before queuing means even if the broker
    or worker is briefly unavailable, we have a persisted record of
    "this email was supposed to be sent" to reconcile against later."""
    job = EmailJob.objects.create(to_email=to_email, subject=subject, body=body)
    send_transactional_email.delay(job.id)
    return job


def _send_via_provider(to_email, subject, body):
    """Stand-in for a real ESP (SES/SendGrid/etc) call. Uses Django's mail
    backend so tests can swap in `django.core.mail.backends.locmem` and
    assert on `django.core.mail.outbox`."""
    send_mail(
        subject=subject,
        message=body,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@example.com"),
        recipient_list=[to_email],
        fail_silently=False,
    )


@shared_task(bind=True, max_retries=None)
def send_transactional_email(self, job_id):
    """
    Delivery semantics: at-least-once (CELERY_TASK_ACKS_LATE=True — see
    settings.py). That means this task WILL occasionally run more than
    once for the same job_id (e.g. worker SIGKILL'd after send succeeds
    but before the broker receives the ack). Idempotency is handled by
    checking `job.status` before doing any provider call: a job already
    marked SENT is a no-op, not a duplicate send.
    """
    try:
        job = EmailJob.objects.get(id=job_id)
    except EmailJob.DoesNotExist:
        logger.warning("send_transactional_email: job %s no longer exists", job_id)
        return

    if job.status == EmailJob.STATUS_SENT:
        return  # idempotent no-op on redelivery after a crash-post-send

    limiter = get_email_rate_limiter()
    allowed, retry_after = limiter.try_acquire()
    if not allowed:
        # Not a failure -- just not our turn yet. Hand the worker slot
        # back immediately (no sleep) and let Celery's scheduler wake us
        # up again once tokens should be available. max_retries=None:
        # rate-limit deferrals don't count toward MAX_SEND_ATTEMPTS.
        raise self.retry(countdown=retry_after, max_retries=None)

    try:
        _send_via_provider(job.to_email, job.subject, job.body)
    except Exception as exc:  # noqa: BLE001 - provider errors are opaque
        _handle_send_failure(self, job, exc)
        return

    with transaction.atomic():
        job.status = EmailJob.STATUS_SENT
        job.attempts += 1
        job.save(update_fields=["status", "attempts", "updated_at"])


def _handle_send_failure(task, job, exc):
    job.attempts += 1
    job.last_error = str(exc)

    if job.attempts >= MAX_SEND_ATTEMPTS:
        job.status = EmailJob.STATUS_DEAD_LETTERED
        job.save(update_fields=["status", "attempts", "last_error", "updated_at"])
        DeadLetterEmail.objects.update_or_create(
            job=job, defaults={"reason": f"Exceeded {MAX_SEND_ATTEMPTS} send attempts: {exc}"}
        )
        logger.error("Dead-lettered EmailJob %s after %s attempts: %s", job.id, job.attempts, exc)
        return

    job.status = EmailJob.STATUS_FAILED
    job.save(update_fields=["status", "attempts", "last_error", "updated_at"])

    # Exponential backoff with jitter so a burst of simultaneous
    # failures (e.g. provider blip affecting many in-flight sends at
    # once) doesn't retry in lockstep and cause a synchronized thundering
    # herd back at the provider the moment it recovers.
    backoff = min(60, 2 ** job.attempts) + random.uniform(0, 1)
    raise task.retry(exc=exc, countdown=backoff, max_retries=None)
