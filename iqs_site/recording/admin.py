from django.contrib import admin

from . import models

for _m in (models.PullStatusEvent, models.PullDataPoint,
           models.DurabilityStatusEvent, models.DurabilityDataPoint,
           models.DurabilityClockReport, models.ManeuverabilityStatusEvent,
           models.LoadToadDataPoint,
           models.EngineDataPoint, models.EngineSerialReport, models.PylonPass):
    admin.site.register(_m)


@admin.register(models.SavedRun)
class SavedRunAdmin(admin.ModelAdmin):
    list_display = ("kind", "run_id", "stale", "results", "note", "updated_at")
    list_filter = ("kind", "stale")
    search_fields = ("=run_id",)
    ordering = ("-updated_at",)
    readonly_fields = ("kind", "run_id", "rows", "results", "note")
    actions = ["save_again"]

    @admin.action(description="Save again from the recorded readings")
    def save_again(self, request, queryset):
        queryset.update(stale=True)
