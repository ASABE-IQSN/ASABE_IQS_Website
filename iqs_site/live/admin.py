from django.contrib import admin

from .models import LiveStream, StateChange


@admin.register(StateChange)
class StateChangeAdmin(admin.ModelAdmin):
    """Read-only list of every run control change."""

    list_display = ("at", "kind", "team_name", "run_id", "action", "what", "who")
    list_filter = ("kind", "action", "by_device", "at")
    search_fields = ("team_name", "made_by", "=run_id")

    @admin.display(description="What changed")
    def what(self, change):
        return ", ".join(f"{k}: {change.old.get(k)} → {v}" for k, v in change.new.items())

    @admin.display(description="Made by")
    def who(self, change):
        return f"{change.made_by} (device)" if change.by_device else change.made_by

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LiveStream)
class LiveStreamAdmin(admin.ModelAdmin):
    list_display = ("shows", "youtube_id", "visible")
    list_editable = ("visible",)
