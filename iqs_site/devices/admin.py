from django.contrib import admin
from django.template.response import TemplateResponse

from .models import DeviceKey


@admin.register(DeviceKey)
class DeviceKeyAdmin(admin.ModelAdmin):
    list_display = ("name", "active", "created_at")
    list_editable = ("active",)
    list_filter = ("active",)
    search_fields = ("name",)
    fields = ("name", "active")

    def has_delete_permission(self, request, obj=None):
        return False  # turn a key off instead, so there is a record of it

    def save_model(self, request, obj, form, change):
        if not change:
            request.new_device_key = obj.set_new_key()
        super().save_model(request, obj, form, change)

    def response_add(self, request, obj, post_url_continue=None):
        # Shown on this one page only.
        return TemplateResponse(request, "admin/devices/devicekey/created.html", {
            **self.admin_site.each_context(request),
            "opts": self.opts, "title": f"Key for {obj.name}", "key": request.new_device_key,
        })
