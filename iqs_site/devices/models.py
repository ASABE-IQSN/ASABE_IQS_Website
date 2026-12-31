import hashlib
import secrets

from django.db import models


class DeviceKey(models.Model):
    """One event-side device's key for sending live data.

    Only a hash is stored. The live API reads this table directly, so keep the
    table and column names in step with it.
    """

    name = models.CharField(max_length=100, help_text="Which device uses it, such as pylon-1 or camera_recorder.")
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    active = models.BooleanField(default=True, help_text="Turn off to stop this device from sending data.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "device_keys"
        ordering = ["name", "-created_at"]

    def __str__(self):
        return self.name

    def set_new_key(self):
        """Give this device a new random key and return it. It can't be read back later."""
        key = secrets.token_hex(32)
        self.key_hash = hashlib.sha256(key.encode()).hexdigest()
        return key
