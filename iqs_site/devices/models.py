import hashlib
import secrets

from django.db import models


def hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


class Key(models.Model):
    """A device's own key. Only a hash is stored."""

    name = models.CharField(max_length=100)
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True

    def __str__(self):
        return self.name

    def set_new_key(self):
        """Give this device a new random key and return it. It can't be read back later."""
        key = secrets.token_hex(32)
        self.key_hash = hash_key(key)
        return key


class DeviceKey(Key):
    """One event-side device's key for sending live data.

    The live API reads this table directly, so keep the table and column names in
    step with it.
    """

    name = models.CharField(max_length=100, help_text="Which device uses it, such as pylon-1 or camera_recorder.")
    active = models.BooleanField(default=True, help_text="Turn off to stop this device from sending data.")

    class Meta:
        db_table = "device_keys"
        ordering = ["name", "-created_at"]


class KeyFob(Key):
    """A handheld fob that starts, holds and stops one event's runs.

    Not a DeviceKey, so its key can't send live data, and a DeviceKey can't change runs.
    """

    # The history of run changes shows this name, so no two fobs share one.
    name = models.CharField(max_length=100, unique=True, help_text="Shown in the history of run changes, such as fob-pull-1.")
    event = models.CharField(
        "for", max_length=16, choices=[("pull", "Pull track"), ("maneuverability", "Maneuverability")],
        help_text="The only runs this fob can start, hold and stop.")
    active = models.BooleanField(default=True, help_text="Turn off to stop this fob from working.")

    class Meta:
        db_table = "key_fobs"
        ordering = ["name"]


class FobPress(models.Model):
    """One button press and what the fob was told, so a repeat gets the same answer."""

    fob = models.ForeignKey(KeyFob, on_delete=models.CASCADE, related_name="presses")
    boot_id = models.CharField(max_length=32)  # new each time the fob starts
    seq = models.PositiveIntegerField()
    button = models.CharField(max_length=8)
    error = models.CharField(max_length=255, blank=True)  # why it was refused, or empty
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "key_fob_presses"
        constraints = [models.UniqueConstraint(fields=["fob", "boot_id", "seq"], name="one_row_per_fob_press")]
