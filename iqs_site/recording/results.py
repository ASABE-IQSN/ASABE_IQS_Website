"""Turn a run's recorded readings into what the website shows.

The recorder saves every reading to the `rec_` tables. Once a run is over, this
fills `pull_data`, `durability_data` and `engine_data` from them, and works out the
run's results. It replaces the on-site `pull_recorder`, and stores the same values,
except that it saves a pull's speed in mph (see `speed_is_mph`).

A run is saved again when more readings for it arrive, so a late one is never lost.
Two things are never overwritten: rows that something else put in those tables (such
as `pull_recorder`), and a result that a person has changed.
"""

import bisect

from django.db import connection, transaction

from events.models import DurabilityData, DurabilityRun, EngineData, Pull, PullData
from live.models import LiveState

from .models import (
    DurabilityClockReport, EngineDataPoint, LoadToadDataPoint, PullDataPoint, SavedRun)

ENGINE_SIGNALS = ("eng_speed", "eng_percent_torque", "coolant_temp", "oil_press", "oil_temp",
                  "fuel_rate", "turbo_boost_press", "throttle_pos", "percent_load", "fuel_level")
BATCH = 1000

# The sled's `speed` is in ft/s, but 10 times too low. The live API makes the same
# correction (SLED_SPEED_SCALE) and sends the result as `speed_mph`.
SLED_SPEED_TO_MPH = 10 * 3600 / 5280


def run_of(row):
    """The (kind, run_id) whose page this recorded row belongs on, or None."""
    if isinstance(row, PullDataPoint):
        kind, run_id = "pull", row.pull_id
    elif isinstance(row, (LoadToadDataPoint, DurabilityClockReport)):
        kind, run_id = "durability", row.run_id
    elif isinstance(row, EngineDataPoint):
        kind, run_id = row.run_type, row.run_id
    else:
        return None
    try:
        return (kind, int(run_id)) if kind in _SAVE else None
    except (TypeError, ValueError):  # no run was live, or it isn't a run's number
        return None


def is_open(kind, run_id):
    """Whether the website's run control has this run under way, even if held."""
    state = LiveState.objects.filter(pk=1).first()
    run = state.runs.get(kind, {}) if state else {}
    return run.get("run_id") == run_id and bool(run.get("open"))


def save_run(saved):
    """Fill the website's tables for one SavedRun, and note how it went."""
    with transaction.atomic():
        saved.note = ""
        _SAVE[saved.kind](saved)
        saved.stale = False
        saved.save()


# ── Reading ────────────────────────────────────────────────────────────────────

def readings(model, fields, **run):
    """(Unix time, *fields) in time order, without the repeats that a retry leaves."""
    rows, last = [], None
    for ts, *values in (model.objects.filter(event_ts__isnull=False, **run)
                        .order_by("event_ts", "id").values_list("event_ts", *fields)):
        if ts != last:
            rows.append((ts.timestamp(), *values))
            last = ts
    return rows


def speed_is_mph(pull_id):
    """Whether this pull's rows in pull_data are in mph.

    If not, they hold the sled's own `speed`: those from pull_recorder, and those we
    saved before 2027.
    """
    saved = SavedRun.objects.filter(kind="pull", run_id=pull_id).first()
    return bool(saved) and saved.results.get("speed_unit") == "mph"


# ── Writing ────────────────────────────────────────────────────────────────────

def _replace(saved, model, run, columns, rows):
    """Put `rows` in the run's part of a table. False if someone else's are there."""
    table = model._meta.db_table
    existing = model.objects.filter(**run)
    count, ours = existing.count(), saved.rows.get(table, 0)
    if not rows and not ours:
        return True
    if count != ours:
        saved.note += (f"{table} left alone: it has {count} rows for this run, and "
                       f"{ours} of them were saved here. ")
        return False
    existing.delete()
    quote = connection.ops.quote_name
    sql = (f"INSERT INTO {quote(table)} ({', '.join(map(quote, columns))}) "
           f"VALUES ({', '.join(['%s'] * len(columns))})")
    with connection.cursor() as cursor:
        for i in range(0, len(rows), BATCH):
            cursor.executemany(sql, rows[i:i + BATCH])
    saved.rows = {**saved.rows, table: len(rows)}
    return True


def _set_results(saved, row, by_hand_wins, **others):
    """Save results on the run, but keep any that a person has typed in."""
    update = dict(others)
    for name, value in by_hand_wins.items():
        now = getattr(row, name)
        if now and now != saved.results.get(name):
            saved.note += f"{name} kept at {now:g}, which wasn't set here. "
        else:
            update[name] = value
    type(row).objects.filter(pk=row.pk).update(**update)


def _number(value):
    return value if isinstance(value, (int, float)) else None


def _save_engine(saved, column):
    rows = [(ts, saved.run_id, *(_number(raw.get(name)) for name in ENGINE_SIGNALS))
            for ts, raw in readings(EngineDataPoint, ["raw"],
                                    run_type=saved.kind, run_id=saved.run_id)]
    _replace(saved, EngineData, {column: saved.run_id}, ["time", column, *ENGINE_SIGNALS], rows)


def _mph(speed, raw):
    """The speed ingest worked out, so a saved pull matches what was shown live."""
    mph = _number(raw.get("speed_mph"))
    return round(speed * SLED_SPEED_TO_MPH, 2) if mph is None and speed is not None else mph


def _save_pull(saved):
    pull = Pull.objects.filter(pk=saved.run_id).first()
    if pull is None:
        saved.note = "There is no such pull. "
        return
    _save_engine(saved, "pull_id")
    sled = [(ts, _mph(speed, raw), force, distance) for ts, speed, raw, force, distance
            in readings(PullDataPoint, ["speed", "raw", "force", "distance"], pull_id=pull.pk)]
    if not sled:
        return
    start, end = sled[0][0], sled[-1][0]
    columns = ["pull_id", "pull_time", "speed", "chain_force", "distance"]
    rows = [(pull.pk, ts - start, *values) for ts, *values in sled]
    if has_time_column():
        columns.append("time")
        rows = [(*row, ts) for row, (ts, *_) in zip(rows, sled)]

    results = {
        "final_distance": max((r[3] for r in sled if r[3] is not None), default=None),
        "top_speed": max((r[1] for r in sled if r[1] is not None), default=None),
    }
    times = {"start_time": round(start), "end_time": round(end)}
    unit = saved.results.get("speed_unit")
    if _replace(saved, PullData, {"pull_id": pull.pk}, columns, rows):
        _set_results(saved, pull, results, **times)
        unit = "mph"
    # With no unit, the rows in pull_data aren't ours. `results` are always in mph.
    saved.results = {**results, **times, **({"speed_unit": unit} if unit else {})}


def has_time_column():
    """pull_data has a `time` column that our model leaves out, and pull_recorder fills."""
    with connection.cursor() as cursor:
        return "time" in {column.name for column in connection.introspection
                          .get_table_description(cursor, PullData._meta.db_table)}


def lap_reports(run_id):
    """The run's (Unix time, laps, time left), and whether the website counted them.

    The on-site lap_counter may have counted the same run. The one that was in charge
    when the run ended wins: the website reports all the time while it is.
    """
    website, site = [], []
    for ts, laps, left, raw in readings(
            DurabilityClockReport, ["lap_count", "time_remaining", "raw"], run_id=run_id):
        (website if raw.get("source") == "website" else site).append((ts, laps, left))
    by_website = bool(website) and (not site or website[-1][0] > site[-1][0] - 5)
    return (website if by_website else site), by_website


def _save_durability(saved):
    run = DurabilityRun.objects.filter(pk=saved.run_id).first()
    if run is None:
        saved.note = "There is no such durability run. "
        return
    _save_engine(saved, "durability_run_id")
    clock, by_website = lap_reports(run.pk)
    clock_times = [ts for ts, *_ in clock]
    rows = []
    for ts, speed, pressure in readings(LoadToadDataPoint, ["speed", "drive_pressure"],
                                        run_id=run.pk):
        if speed is None or pressure is None:  # the table needs both
            continue
        # The laps and clock at that moment: the last report before it.
        i = bisect.bisect_right(clock_times, ts)
        laps, remaining = clock[i - 1][1:] if i else (None, None)
        # Not horsepower. See D8 in the design spec.
        rows.append((run.pk, speed, pressure, speed * pressure, laps, remaining))
    _replace(saved, DurabilityData, {"durability_run_id": run.pk},
             ["durability_run_id", "speed", "pressure", "power", "lap_count",
              "time_remaining"], rows)

    counts = [n for _, n, _ in clock if n is not None]
    # The on-site counter goes back to 0 as the run ends. The website's doesn't, and a
    # late pass can correct it.
    laps = (counts[-1] if by_website else max(counts)) if counts else None
    if laps is not None:
        _set_results(saved, run, {"total_laps": laps})
        saved.results = {"total_laps": laps}


_SAVE = {"pull": _save_pull, "durability": _save_durability}
