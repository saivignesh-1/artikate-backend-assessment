import uuid

from django.db import models


class EmailJob(models.Model):
    """One row per transactional email send attempt series. `idempotency_key`
    is what makes retries safe: the task looks up-or-creates by this key
    before sending, so a redelivered-but-already-sent message (e.g. after
    a SIGKILL between "send succeeded" and "ack sent") doesn't double-send.
    """

    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_DEAD_LETTERED = "dead_lettered"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"),
        (STATUS_DEAD_LETTERED, "Dead-lettered"),
    ]

    idempotency_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    to_email = models.EmailField()
    subject = models.CharField(max_length=255)
    body = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status"])]

    def __str__(self):
        return f"EmailJob({self.to_email}, {self.status})"


class DeadLetterEmail(models.Model):
    """Terminal home for jobs that exhausted retries. Kept separate from
    EmailJob (rather than just a status flag) so an ops dashboard/alert
    can watch one small, always-actionable table instead of filtering a
    high-volume one."""

    job = models.OneToOneField(EmailJob, on_delete=models.CASCADE, related_name="dead_letter")
    reason = models.TextField()
    failed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"DeadLetter(job={self.job_id})"
