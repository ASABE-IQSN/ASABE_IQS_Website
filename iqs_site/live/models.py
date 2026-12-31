import re

from django.core.exceptions import ValidationError
from django.db import models


class LiveState(models.Model):
    """The current run of each event. One row (pk 1), so every read is consistent.

    Change it only through live.run_state, which also saves history and tells
    the live pages.
    """

    seq = models.PositiveIntegerField(default=0)  # goes up by one with each change
    event_id = models.IntegerField(null=True)
    changed_at = models.FloatField(default=0)  # Unix time
    # "pull", "maneuverability" and "durability" -> see run_state.EMPTY
    runs = models.JSONField(default=dict)

    class Meta:
        db_table = "live_state"


class StateChange(models.Model):
    """One change to the live state: who made it, and what it did."""

    seq = models.PositiveIntegerField()
    at = models.DateTimeField(auto_now_add=True)
    event_id = models.IntegerField()
    kind = models.CharField("event", max_length=16)
    action = models.CharField(max_length=16)
    run_id = models.IntegerField(null=True)
    team_name = models.CharField(max_length=255, blank=True)
    # Only the values that changed.
    old = models.JSONField()
    new = models.JSONField()
    made_by = models.CharField(max_length=150)  # username or device name
    by_device = models.BooleanField(default=False)

    class Meta:
        db_table = "live_state_changes"
        ordering = ["-id"]
        indexes = [models.Index(fields=["kind", "run_id"], name="live_change_run_idx")]

    def __str__(self):
        return f"{self.kind} {self.action} #{self.seq}"


_YOUTUBE_ID = re.compile(r"[\w-]{11}")
_YOUTUBE_LINK = re.compile(r"(?:youtu\.be/|[?&]v=|/embed/|/live/|/shorts/)([\w-]{11})(?![\w-])")


class LiveStream(models.Model):
    """The YouTube stream to show for each event, on the website and in the app."""

    class Shows(models.TextChoices):
        PULL = "pull", "Pull"
        MANEUVERABILITY = "maneuverability", "Maneuverability"
        DURABILITY = "durability", "Durability"

    shows = models.CharField(max_length=16, choices=Shows.choices, unique=True)
    youtube_id = models.CharField(
        "YouTube link or video ID", max_length=200,
        help_text="Paste the link to the stream. It is shortened to the video's ID.")
    visible = models.BooleanField(
        default=True, help_text="Turn off to hide the video on the live page and in the app.")

    class Meta:
        db_table = "live_streams"
        ordering = ["pk"]

    def __str__(self):
        return self.get_shows_display()

    def clean(self):
        link = self.youtube_id.strip()
        found = _YOUTUBE_LINK.search(link)
        if found:
            self.youtube_id = found[1]
        elif _YOUTUBE_ID.fullmatch(link):
            self.youtube_id = link
        else:
            raise ValidationError({"youtube_id": "This isn't a YouTube video link."})

    @classmethod
    def id_for(cls, shows):
        """The video to show, or None."""
        return (cls.objects.filter(shows=shows, visible=True)
                .values_list("youtube_id", flat=True).first())
