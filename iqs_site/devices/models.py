import hashlib
import re
import secrets

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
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


class SiteDevice(models.Model):
    """A camera, or anything else at the event that can't tell us its address itself.

    The venue hands out the addresses, so on-site programs look for the MAC address on the
    network. The live API reads this table directly, so keep the table and column names in
    step with it.
    """

    name = models.CharField(
        max_length=40, unique=True,
        validators=[RegexValidator(r"^[a-z][a-z0-9_]*$", "Use small letters, digits and _, such as ptz_1.")],
        help_text="What the on-site programs' settings call it, such as ptz_1.")
    mac = models.CharField(
        "MAC address", max_length=17, blank=True,
        help_text="On the camera's label, or in its own web page. It never changes, so programs find the "
                  "camera by it at every event.")
    ip = models.GenericIPAddressField(
        "fixed address", protocol="IPv4", null=True, blank=True,
        help_text="Leave empty. Only for when it can't be found by itself: programs then try this first.")

    class Meta:
        db_table = "site_devices"
        ordering = ["name"]
        verbose_name = "camera or fixed address"
        verbose_name_plural = "cameras and fixed addresses"

    def __str__(self):
        return self.name

    def clean(self):
        digits = re.sub(r"[-:.\s]", "", self.mac).lower()
        if digits and not re.fullmatch(r"[0-9a-f]{12}", digits):
            raise ValidationError({"mac": "A MAC address has 12 digits and letters a to f, such as d4:e0:8e:12:34:56."})
        self.mac = ":".join(re.findall("..", digits))
        if not self.mac and not self.ip:
            raise ValidationError("Fill in the MAC address, or a fixed address.")
        if self.mac and SiteDevice.objects.filter(mac=self.mac).exclude(pk=self.pk).exists():
            raise ValidationError({"mac": "Another one has this MAC address."})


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
