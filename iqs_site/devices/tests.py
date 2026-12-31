import hashlib
import re

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import DeviceKey, KeyFob


class DeviceKeyAdminTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin"))

    def add(self, name):
        page = self.client.post(reverse("admin:devices_devicekey_add"), {"name": name, "active": "on"})
        return re.search(r'value="([0-9a-f]{64})"', page.content.decode()).group(1)

    def test_key_shown_once_and_stored_as_hash(self):
        key = self.add("pylon-1")
        row = DeviceKey.objects.get()
        self.assertEqual(row.key_hash, hashlib.sha256(key.encode()).hexdigest())
        self.assertNotEqual(self.add("pylon-2"), key)
        for url in (reverse("admin:devices_devicekey_changelist"),
                    reverse("admin:devices_devicekey_change", args=[row.pk])):
            page = self.client.get(url)
            self.assertNotContains(page, key)
            self.assertNotContains(page, row.key_hash)

    def test_editing_keeps_the_key(self):
        self.add("pylon-1")
        before = DeviceKey.objects.get()
        self.client.post(reverse("admin:devices_devicekey_change", args=[before.pk]), {"name": "pylon-1"})
        after = DeviceKey.objects.get()
        self.assertEqual((after.key_hash, after.active), (before.key_hash, False))

    def test_only_people_with_permission(self):
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        self.assertEqual(self.client.get(reverse("admin:devices_devicekey_add")).status_code, 403)

    def test_key_fob(self):
        page = self.client.post(reverse("admin:devices_keyfob_add"),
                                {"name": "fob-pull-1", "event": "pull", "active": "on"})
        self.assertContains(page, reverse("admin:devices_keyfob_changelist"))
        key = re.search(r'value="([0-9a-f]{64})"', page.content.decode()).group(1)
        fob = KeyFob.objects.get()
        self.assertEqual((fob.event, fob.key_hash), ("pull", hashlib.sha256(key.encode()).hexdigest()))
        self.assertFalse(DeviceKey.objects.exists())
