from django.contrib import admin
from django.template.response import TemplateResponse

from .models import DeviceKey, KeyFob, SiteDevice


class KeyAdmin(admin.ModelAdmin):
    list_editable = ("active",)
    search_fields = ("name",)

    def has_delete_permission(self, request, obj=None):
        return False  # turn a key off instead, so there is a record of it

    def save_model(self, request, obj, form, change):
        if not change:
            request.new_device_key = obj.set_new_key()
        super().save_model(request, obj, form, change)

    def response_add(self, request, obj, post_url_continue=None):
        # Shown on this one page only.
        return TemplateResponse(request, "admin/devices/key_created.html", {
            **self.admin_site.each_context(request),
            "opts": self.opts, "title": f"Key for {obj.name}", "key": request.new_device_key,
        })


@admin.register(DeviceKey)
class DeviceKeyAdmin(KeyAdmin):
    list_display = ("name", "active", "created_at")
    list_filter = ("active",)
    fields = ("name", "active")


@admin.register(SiteDevice)
class SiteDeviceAdmin(admin.ModelAdmin):
    list_display = ("name", "mac", "ip")


@admin.register(KeyFob)
class KeyFobAdmin(KeyAdmin):
    list_display = ("name", "event", "active", "created_at")
    list_filter = ("event", "active")
    fields = ("name", "event", "active")
