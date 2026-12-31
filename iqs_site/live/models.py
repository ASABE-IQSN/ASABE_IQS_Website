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
