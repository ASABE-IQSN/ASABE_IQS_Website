"""A run's data in time order, for the replay servers and the replay overlay.

The message is described in the mega repo's docs/spec/interfaces.md (Replay data).

`t` counts from the same moment as the replay clock and the recorded videos: when
run control started the run. Runs from before run control count from their first
reading instead.
"""
import bisect

from django.db import connection
from django.db.models import FloatField, Value
from django.db.models.expressions import RawSQL
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from events.models import PullData, TractorEvent
from events.run_states import DNC, DONE
from live.run_state import MODELS, ended_at, started_at
from recording.models import DurabilityClockReport, LoadToadDataPoint, SavedRun
from recording.results import has_time_column, readings

# pull_data has the sled's speed as it was sent: ft/s, but 10 times too low. The live
# API's SLED_SPEED_SCALE makes the same correction for the live pages.
SLED_SPEED_TO_MPH = 10 * 3600 / 5280

# A durability run is 20 minutes long, so its readings are thinned out to this.
DURABILITY_STEP_S = 0.1


def _pull(pull, start):
    """The start, and (Unix time, distance, speed_mph, force) in time order."""
    ts = (RawSQL(f"{connection.ops.quote_name(PullData._meta.db_table)}."
                 f"{connection.ops.quote_name('time')}", [])
          if has_time_column() else Value(None, output_field=FloatField()))
    rows = [(at, t or 0, distance, None if speed is None else round(speed * SLED_SPEED_TO_MPH, 2),
             force)
            for at, t, distance, speed, force in PullData.objects.filter(pull=pull)
            .annotate(ts=ts).values_list("ts", "pull_time", "distance", "speed", "chain_force")]
    # Without its own time, a reading is placed by the start that was saved with the
    # pull. That is in whole seconds, so it can be off by up to one.
    base = pull.start_time or start or 0
    rows = sorted(((at if at is not None else base + t, t, *values)
                   for at, t, *values in rows), key=lambda row: row[0])
    if start is None:
        start = rows[0][0] - rows[0][1] if rows else pull.start_time
    return start, [(at, *values) for at, _, *values in rows]


def _durability(run, start):
    """The start, and (Unix time, speed_mph, pressure, laps, time_remaining)."""
    clock = readings(DurabilityClockReport, ["lap_count", "time_remaining"], run_id=run.pk)
    clock_times = [ts for ts, *_ in clock]
    rows = []
    for ts, speed, pressure in readings(LoadToadDataPoint, ["speed", "drive_pressure"],
                                        run_id=run.pk):
        # A little less than the step, so that readings 0.1 s apart are all kept.
        if rows and ts - rows[-1][0] < DURABILITY_STEP_S * 0.95:
            continue
        i = bisect.bisect_right(clock_times, ts)  # the last clock message before it
        rows.append((ts, speed, pressure, *(clock[i - 1][1:] if i else (None, None))))
    if start is None and rows:
        start = rows[0][0]
    return start, rows


SAMPLES = {
    "pull": (_pull, ("distance", "speed_mph", "force")),
    "durability": (_durability, ("speed_mph", "pressure", "lap_count", "time_remaining")),
    "maneuverability": (lambda run, start: (start, []), ()),  # nothing is measured
}


@api_view(["GET"])
@permission_classes([AllowAny])
def replay_run(request, run_type, run_id):
    if run_type not in MODELS:
        raise NotFound(f"run_type must be one of: {', '.join(MODELS)}.")
    # Only pulls have a hook, and maneuverability runs have no tractor.
    related = [name for name in ("team", "event", "hook", "tractor")
               if hasattr(MODELS[run_type], name)]
    run = get_object_or_404(MODELS[run_type].objects.select_related(*related), pk=run_id)
    # Read before the samples, so they can't be older than what this says.
    over = run.shown_state in DONE | DNC
    complete = over and not SavedRun.objects.filter(
        kind=run_type, run_id=run_id, stale=True).exists()

    read, names = SAMPLES[run_type]
    start, rows = read(run, started_at(run_type, run_id))
    end = (ended_at(run_type, run_id) or getattr(run, "end_time", None)) if over else None
    hook, tractor = getattr(run, "hook", None), getattr(run, "tractor", None)
    if tractor is None:  # then it is the one the team entered in the event
        entry = (TractorEvent.objects.filter(event_id=run.event_id, team_id=run.team_id)
                 .select_related("tractor").order_by("pk").first())
        tractor = entry and entry.tractor
    response = Response({
        "run_type": run_type,
        "run_id": run_id,
        "event_id": run.event_id,
        "team_id": run.team_id,
        "team_name": run.team.team_name,
        "team_number": run.team.team_number,
        "tractor_id": tractor.pk if tractor else None,
        "tractor_name": tractor.tractor_name if tractor else None,
        "hook_id": hook.pk if hook else None,
        "hook_name": hook.hook_name if hook else None,
        "state": run.shown_state,
        "complete": complete,
        "started_at": round(start, 3) if start else None,
        "ended_at": round(end, 3) if end else None,
        "samples": {
            "t": [round(row[0] - start, 3) for row in rows],
            **{name: [row[i] for row in rows] for i, name in enumerate(names, 1)},
        },
    })
    response["Cache-Control"] = "no-store"
    return response
