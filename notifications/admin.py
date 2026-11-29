from django.contrib import admin

from .models import Notification, PushDevice


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "order", "is_read", "created_at")
    list_filter = ("is_read", "created_at")
    search_fields = ("user__username", "message")
    readonly_fields = ("created_at",)
    ordering = ("-created_at",)


@admin.register(PushDevice)
class PushDeviceAdmin(admin.ModelAdmin):
    list_display = ("user", "platform", "is_active", "created_at", "last_seen_at")
    list_filter = ("platform", "is_active", "created_at")
    search_fields = (
        "user__username",
        "user__first_name",
        "user__last_name",
        "user__email",
        "user__phone",
    )
    list_select_related = ("user",)
    readonly_fields = ("user", "platform", "is_active", "created_at", "last_seen_at")
    exclude = ("token",)
    ordering = ("-last_seen_at",)

    def has_add_permission(self, request):
        return False
