from django.contrib import admin

from jobqueue.models import DeadLetterEmail, EmailJob


@admin.register(EmailJob)
class EmailJobAdmin(admin.ModelAdmin):
    list_display = ("id", "to_email", "status", "attempts", "created_at")
    list_filter = ("status",)
    search_fields = ("to_email",)


@admin.register(DeadLetterEmail)
class DeadLetterEmailAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "failed_at")
