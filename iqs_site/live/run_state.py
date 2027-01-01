"""Which run is current for each event, and whether it is running.

The rules are in the mega repo's docs/spec/run-state.md and the messages in
docs/spec/interfaces.md. Everything that changes the state goes through `act`,
which saves the change with its history and then tells the live pages.
"""
import copy
import json
import logging
import time

import redis as redis_lib
import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from events.models import (
    DurabilityRun, Event, EventTeam, Hook, ManeuverabilityRun, Pull, Team, TractorEvent)
from events.run_states import DNC, DONE, OUT, SCRATCHED, UPCOMING, current_name
from events.tasks import recompute_pull_etas

from .models import LiveState, StateChange
from .tasks import check_durability_clock

logger = logging.getLogger(__name__)

MODELS = {
    "pull": Pull,
    "maneuverability": ManeuverabilityRun,
    "durability": DurabilityRun,
}
# What can be switched between auto and manual. In auto, live/rules.py passes on
# what the site reports, with the actions in FROM_SITE.
AUTO_ITEMS = {
    "pull": ("team", "start_stop"),
    "maneuverability": ("team",),
    "durability": ("team", "start_stop", "laps", "finish"),
}
# A durability run ends when its clock runs out, unless an operator turns that off.
AUTO_ON = {("durability", "finish")}
EMPTY = {
    "run_id": None,
    "hook_id": None,  # pulls only
    "track": "stopped",  # running, held or stopped
    "open": False,  # started and not finished yet, even if the track is stopped
    "started_at": None,
    "ended_at": None,
    "auto": {},
    "flags": [],
    # Only for the auto rules:
    "running_since": None,  # when the track last went to running
    "engine_hold": False,  # held because the engine went off, not by an operator
    "kept": None,  # {"run_id", "team_id"}: an operator said this engine is fine here
    "last_team_id": None,  # whose tractor the last run had, which may not have left yet
    # Durability only. From live/laps.py, so it changes without `seq` or the history.
    "lap_count": None,
}
PRIVATE = ("open", "running_since", "engine_hold", "kept", "last_team_id", "lap_count")
CLOCK_S = 20 * 60
# The durability clock. While it runs, `remaining_s` was true at `as_of` (Unix
# time) and screens count down from there. While it is stopped, `as_of` is None.
FULL_CLOCK = {"running": False, "remaining_s": CLOCK_S, "as_of": None}
# Until it is started or reset by hand, the first pylon pass starts it.
NEW_CLOCK = {**FULL_CLOCK, "ready": True}

# Must match SSE_app.py in the live API.
CHANNEL = "run:state"
SNAPSHOT_KEY = "run:state:latest"


class Refused(Exception):
    """The change isn't allowed. The text is shown to the operator."""


class OutOfDate(Refused):
    """Someone else changed the state first."""


def _run_of(state, kind):
    extra = {"clock": NEW_CLOCK} if kind == "durability" else {}
    return {**copy.deepcopy(EMPTY), **extra, **state.runs.get(kind, {})}


def _auto(kind, run):
    return {item: run["auto"].get(item, (kind, item) in AUTO_ON) for item in AUTO_ITEMS[kind]}


def is_auto(kind, run, item):
    return _auto(kind, run)[item]


def _stopped(clock, now=None):
    """The clock, stopped at what it showed `now`."""
    if not clock["running"]:
        return clock
    left = max(0, clock["remaining_s"] - max(0, (now or time.time()) - clock["as_of"]))
    return {"running": False, "remaining_s": round(left, 1), "as_of": None}


def time_left(clock):
    return _stopped(clock)["remaining_s"]


def _runs_out_at(clock):
    return clock["as_of"] + clock["remaining_s"] if clock["running"] else None


def _active_event_id():
    return Event.objects.filter(event_active=True).values_list("pk", flat=True).first()


def _find(kind, run_id, event_id):
    if type(run_id) is not int:
        raise Refused("run_id is required.")
    row = (MODELS[kind].objects.select_related("team")
           .filter(pk=run_id, event_id=event_id).first())
    if row is None:
        raise Refused(f"There is no {kind} run {run_id} in the active event.")
    return row


def _upcoming(kind, event_id, run):
    """Runs still to come, other than the current one. A pull's stay on its hook."""
    rows = MODELS[kind].objects.filter(event_id=event_id, state__in=UPCOMING)
    if kind == "pull":
        rows = rows.filter(hook_id=run["hook_id"])
    return rows.exclude(pk=run["run_id"]) if run["run_id"] else rows


def _next_run_id(kind, event_id, run):
    if kind == "pull" and not run["hook_id"]:
        return None
    rows = list(_upcoming(kind, event_id, run).order_by("run_order", "pk")
                .values_list("pk", "state"))
    on_deck = [pk for pk, state in rows if state == "ON_DECK"]
    return (on_deck or [pk for pk, _ in rows] or [None])[0]


def _checked_in(kind, rows):
    """Which of these runs, as (run_id, state), have a team that has checked in.

    A run on deck no longer says so itself, so its history does.
    """
    deck = [pk for pk, state in rows if state == "ON_DECK"]
    last = dict(StateChange.objects.filter(
        kind=kind, run_id__in=deck, action__in=("check_in", "undo_check_in"))
        .order_by("id").values_list("run_id", "action")) if deck else {}
    return {pk for pk, state in rows
            if state == "CHECKED_IN" or (state == "ON_DECK" and last.get(pk) == "check_in")}


# ── Reading ────────────────────────────────────────────────────────────────────

def message(state=None, staff=False):
    """The state message. `flags` and `open` are only for staff; the rest is public."""
    state = state or LiveState.objects.filter(pk=1).first() or LiveState()
    event_id = _active_event_id()
    out = {"seq": state.seq, "ts": state.changed_at, "event_id": event_id}
    for kind, model in MODELS.items():
        out[kind] = None
        if state.event_id != event_id or kind not in state.runs:
            continue
        run = _run_of(state, kind)
        row = model.objects.select_related("team").filter(pk=run["run_id"]).first()
        section = {
            "run_id": run["run_id"],
            "team_id": row.team_id if row else None,
            "team_name": row.team.team_name if row else None,
            "state": current_name(row.state) if row else None,
            "track": run["track"],
            "started_at": run["started_at"],
            "ended_at": run["ended_at"],
            "next_run_id": _next_run_id(kind, event_id, run),
            "auto": _auto(kind, run),
        }
        if kind == "pull":
            section["hook_id"] = run["hook_id"]
        if kind == "durability":
            section["clock"] = run["clock"] if row else None
            # When this is None, the on-site lap_counter counts (dur_clock on the live feed).
            section["lap_count"] = run["lap_count"] if row and is_auto(kind, run, "laps") else None
        if staff:
            section["flags"] = run["flags"]
            section["open"] = run["open"]
            section["engine_hold"] = run["engine_hold"]
        out[kind] = section
    return out


def run_lists():
    """Every hook, team and run of the active event, for run control and announcers."""
    event = Event.objects.filter(event_active=True).first()
    out = {"event_name": event.event_name if event else None, "hooks": [],
           "teams": [], "runs": {}}
    for kind, model in MODELS.items():
        fields = ["pk", "state", "run_order", "team_id", "team__team_name", "team__team_number"]
        if kind == "pull":
            fields.append("hook_id")
        rows = list(model.objects.filter(event=event).order_by("run_order", "pk")
                    .values(*fields)) if event else []
        arrived = _checked_in(kind, [(row["pk"], row["state"]) for row in rows])
        out["runs"][kind] = [
            {"run_id": row["pk"], "state": current_name(row["state"]),
             "run_order": row["run_order"], "team_id": row["team_id"], "team_name": row["team__team_name"],
             "team_number": row["team__team_number"], "hook_id": row.get("hook_id"),
             "checked_in": row["pk"] in arrived}
            for row in rows]
    if event:
        out["hooks"] = [
            {"hook_id": pk, "name": name or f"Hook {pk}"}
            for pk, name in Hook.objects.filter(event=event).order_by("start_time", "pk")
            .values_list("pk", "hook_name")]
        out["teams"] = [
            {"team_id": pk, "name": name, "number": number}
            for pk, name, number in EventTeam.objects.filter(event=event)
            .order_by("team__team_name").values_list("team_id", "team__team_name", "team__team_number")
            .distinct()]
    return out


# ── Changing ───────────────────────────────────────────────────────────────────

def _save_row(row, state, **fields):
    row.state = state
    row.updated_at = timezone.now()
    row.updated_by_source = "website"
    for name, value in fields.items():
        setattr(row, name, value)
    row.save(update_fields=["state", "updated_at", "updated_by_source", *fields])


def _last_saved(field, kind, run_id):
    for new in (StateChange.objects.filter(kind=kind, run_id=run_id)
                .order_by("-id").values_list("new", flat=True)):
        if new.get(field):
            return new[field]
    return None


def started_at(kind, run_id):
    """When run control first started a run, or None if it never did."""
    return _last_saved("started_at", kind, run_id)


def ended_at(kind, run_id):
    """When run control last ended a run, or None. It may have been reopened since."""
    return _last_saved("ended_at", kind, run_id)


def _first_start(kind, row):
    """When a run that is over first started, so reopening it keeps its start."""
    return started_at(kind, row.pk) or getattr(row, "start_time", None)


def _last_clock(row):
    """What a durability run's clock last showed, so going back to it keeps its time."""
    for new in (StateChange.objects.filter(kind="durability", run_id=row.pk)
                .order_by("-id").values_list("new", flat=True)):
        if "clock" in new:
            return _stopped(new["clock"])
    return NEW_CLOCK


def _select(kind, run, row):
    if run["run_id"] == row.pk:
        return
    if run["open"]:
        raise Refused("Finish the current run or mark it DNC first.")
    over = row.state in DONE | DNC
    run.update(run_id=row.pk, track="stopped", ended_at=None,
               started_at=_first_start(kind, row) if over else None)
    if kind == "pull":
        run["hook_id"] = row.hook_id
    if kind == "durability":
        run.update(clock=_last_clock(row), lap_count=None)


def _check_track_free(kind, state):
    """A pull is never live together with another run."""
    for other in MODELS:
        if other != kind and "pull" in (kind, other) and _run_of(state, other)["open"]:
            raise Refused(f"A {other} run is still live. Finish it first.")


def _select_run(state, kind, run, data):
    _select(kind, run, _find(kind, data.get("run_id"), state.event_id))


def _start(state, kind, run, data):
    row = _find(kind, data.get("run_id", run["run_id"]), state.event_id)
    _select(kind, run, row)
    if run["track"] == "running":
        raise Refused("This run is already running.")
    if not run["open"]:
        if row.state in DONE | DNC:
            raise Refused("This run is over. Reopen it to go on.")
        if row.state in OUT:
            raise Refused("This run was scratched.")
        _check_track_free(kind, state)
        now = time.time()
        run.update(open=True, started_at=now, ended_at=None)
        _save_row(row, "RUNNING",
                  **({"start_time": int(now), "end_time": None} if kind == "pull" else {}))
    run.update(track="running", running_since=time.time())


def _reopen(state, kind, run, data):
    row = _find(kind, data.get("run_id", run["run_id"]), state.event_id)
    _select(kind, run, row)
    if run["open"] or row.state not in DONE | DNC:
        raise Refused("Only a run that is over can be reopened.")
    _check_track_free(kind, state)
    run.update(open=True, track="running", running_since=time.time(), ended_at=None,
               started_at=run["started_at"] or time.time())
    _save_row(row, "RUNNING",
              **({"start_time": int(run["started_at"]), "end_time": None}
                 if kind == "pull" else {}))


def _current(state, kind, run, data, must_be_open=True):
    """The current run's row. A run_id for any other run is refused."""
    if run["run_id"] is None:
        raise Refused("No run is selected.")
    if data.get("run_id", run["run_id"]) != run["run_id"]:
        raise Refused("That isn't the current run.")
    if must_be_open and not run["open"]:
        raise Refused("This run isn't live.")
    return _find(kind, run["run_id"], state.event_id)


def _hold(state, kind, run, data):
    _current(state, kind, run, data)
    if run["track"] == "stopped":
        raise Refused("This run is stopped. Start it before holding it.")
    run["track"] = "held"


def _stop(state, kind, run, data):
    _current(state, kind, run, data)
    run["track"] = "stopped"
    if kind == "durability":
        run["clock"] = _stopped(run["clock"])


def _end(state_name, kind, run, row, at=None):
    fields = {}
    if run["open"]:
        run["last_team_id"] = _engine_team(run, row)
        run.update(open=False, track="stopped", ended_at=at or time.time())
        if kind == "durability":
            run["clock"] = _stopped(run["clock"], run["ended_at"])
        if kind == "pull":
            fields["end_time"] = int(run["ended_at"])
    _save_row(row, state_name, **fields)


def _finish(state, kind, run, data):
    _end("COMPLETED", kind, run, _current(state, kind, run, data))


def _dnc(state, kind, run, data):
    row = _current(state, kind, run, data, must_be_open=False)
    if not run["open"] and row.state in DONE | OUT:
        raise Refused("This run is already over.")
    if not run["open"]:
        _drop_flags(run, row.pk)  # it never ran, so there is no team to correct
    _end("DNC", kind, run, row)


def _set_next(state, kind, run, data):
    row = _find(kind, data.get("run_id"), state.event_id)
    if row.pk == run["run_id"] or row.state not in UPCOMING:
        raise Refused("Only a run that is still to come can be next.")
    if kind == "pull":
        if not run["hook_id"]:
            raise Refused("Choose a hook first.")
        if row.hook_id != run["hook_id"]:
            raise Refused("That pull is on another hook.")
    if row.pk == _next_run_id(kind, state.event_id, run):
        return
    # One run on deck at a time.
    for other in _upcoming(kind, state.event_id, run).filter(state="ON_DECK").exclude(pk=row.pk):
        arrived = _checked_in(kind, [(other.pk, other.state)])
        _save_row(other, "CHECKED_IN" if arrived else "SCHEDULED")
    _save_row(row, "ON_DECK")


def _set_hook(state, kind, run, data):
    hook_id = data.get("hook_id")
    if kind != "pull":
        raise Refused("Only pulls have a hook.")
    if type(hook_id) is not int or not Hook.objects.filter(
            pk=hook_id, event_id=state.event_id).exists():
        raise Refused("There is no such hook in the active event.")
    if run["hook_id"] == hook_id:
        return
    if run["open"]:
        raise Refused("Finish the current run or mark it DNC first.")
    kept = {k: run[k] for k in ("auto", "flags", "last_team_id")}
    run.update({**copy.deepcopy(EMPTY), **kept, "hook_id": hook_id})


def _set_auto(state, kind, run, data):
    item, value = data.get("item"), data.get("value")
    if item not in AUTO_ITEMS[kind]:
        raise Refused(f"item must be one of: {', '.join(AUTO_ITEMS[kind])}.")
    if type(value) is not bool:
        raise Refused("value must be true or false.")
    if _auto(kind, run)[item] != value:
        run["auto"] = {**run["auto"], item: value}


def _drop_flags(run, *run_ids):
    run["flags"] = [f for f in run["flags"] if f.get("run_id") not in run_ids]


def _clear_flag(state, kind, run, data):
    """The run's team is right. The same engine doesn't raise the flag for it again."""
    cleared = [f for f in run["flags"] if f["kind"] == data.get("kind")
               and data.get("run_id") in (None, f.get("run_id"))]
    run["flags"] = [f for f in run["flags"] if f not in cleared]
    for flag in cleared:
        if flag.get("detected_team_id"):
            run["kept"] = {"run_id": flag["run_id"], "team_id": flag["detected_team_id"]}


def _clock_of(state, kind, run, data):
    if kind != "durability":
        raise Refused("Only durability has a clock.")
    _current(state, kind, run, data)
    return run["clock"]


def _clock_start(state, kind, run, data):
    clock = _clock_of(state, kind, run, data)
    if clock["running"]:
        return
    if run["track"] == "stopped":
        raise Refused("This run is stopped. Start it before its clock.")
    if clock["remaining_s"] <= 0:
        raise Refused("The clock has run out. Reset it first.")
    run["clock"] = {"running": True, "remaining_s": clock["remaining_s"], "as_of": time.time()}


def _clock_stop(state, kind, run, data):
    run["clock"] = _stopped(_clock_of(state, kind, run, data))


def _clock_reset(state, kind, run, data):
    _clock_of(state, kind, run, data)
    run["clock"] = FULL_CLOCK


def _clock_out(state, kind, run, data):
    """The clock reached zero. Sent by `check_clock`, not by a button."""
    end = _runs_out_at(_clock_of(state, kind, run, data))
    if end is None or end > time.time():
        raise Refused("The clock hasn't run out.")
    run["clock"] = _stopped(run["clock"], end)
    if _auto(kind, run)["finish"]:
        _end("COMPLETED", kind, run, _current(state, kind, run, data), at=end)


def _set_checked_in(state, kind, run, data, arrived):
    row = _find(kind, data.get("run_id"), state.event_id)
    if row.state not in UPCOMING:
        raise Refused("Only a run that is still to come can be checked in.")
    if bool(_checked_in(kind, [(row.pk, row.state)])) == arrived:
        return None
    if row.state != "ON_DECK":
        _save_row(row, "CHECKED_IN" if arrived else "SCHEDULED")
    return row, {"checked_in": not arrived}, {"checked_in": arrived}


def _check_in(state, kind, run, data):
    return _set_checked_in(state, kind, run, data, True)


def _undo_check_in(state, kind, run, data):
    return _set_checked_in(state, kind, run, data, False)


def _add_run(state, kind, run, data):
    """Another pull on the current hook, or another durability run, last in the order."""
    team_id = data.get("team_id")
    if kind == "maneuverability":
        raise Refused("Only pulls and durability runs can be added here.")
    if kind == "pull" and not run["hook_id"]:
        raise Refused("Choose a hook first.")
    if type(team_id) is not int or not EventTeam.objects.filter(
            event_id=state.event_id, team_id=team_id).exists():
        raise Refused("Choose a team that is in the active event.")
    model = MODELS[kind]
    rows = model.objects.filter(event_id=state.event_id)
    where = {}
    if kind == "pull":
        where = {"hook_id": run["hook_id"]}
    last = rows.filter(**where).aggregate(last=Max("run_order"))["last"] or 0
    row = model.objects.create(
        event_id=state.event_id, team_id=team_id, run_order=last + 1, state="SCHEDULED",
        tractor_id=_tractor_id(state.event_id, team_id),
        updated_at=timezone.now(), updated_by_source="website", **where)
    return row, {"added": False}, {"added": True}


def _tractor_id(event_id, team_id):
    return (TractorEvent.objects.filter(event_id=event_id, team_id=team_id)
            .values_list("tractor_id", flat=True).first())


def _set_team(state, kind, run, data):
    """Correct the team of a run that has started, such as when the wrong one pulled.

    If that team still has a run to come (on the same hook), the two swap, so each
    still gets its turn.
    """
    row = _find(kind, data.get("run_id", run["run_id"]), state.event_id)
    team_id = data.get("team_id")
    if row.state in UPCOMING | OUT:
        raise Refused("This run hasn't started. Get the right team's run ready instead.")
    entry = EventTeam.objects.select_related("team").filter(
        event_id=state.event_id, team_id=team_id if type(team_id) is int else None).first()
    if entry is None:
        raise Refused("Choose a team that is in the active event.")
    if row.team_id == team_id:
        return None
    was, now = {"team": row.team.team_name}, {"team": entry.team.team_name}
    has_tractor = hasattr(row, "tractor_id")
    others = MODELS[kind].objects.filter(
        event_id=state.event_id, team_id=team_id, state__in=UPCOMING)
    if kind == "pull":
        others = others.filter(hook_id=row.hook_id)
    other = others.order_by("run_order", "pk").first()
    if other:
        fields = {"team_id": row.team_id, **({"tractor_id": row.tractor_id} if has_tractor else {})}
        tractor_id = other.tractor_id if has_tractor else None
        _save_row(other, other.state, **fields)
        now["swapped_with_run"] = other.pk
        was["swapped_with_run"] = None
    else:
        tractor_id = _tractor_id(state.event_id, team_id) if has_tractor else None
    row.team = entry.team
    _save_row(row, row.state, **({"team_id": team_id, "tractor_id": tractor_id}
                                 if has_tractor else {"team_id": team_id}))
    _drop_flags(run, row.pk, *([other.pk] if other else []))
    return row, was, now


# ── What the site reports, passed on by live/rules.py ──────────────────────────
# In manual these change nothing. They check everything again here, because an
# operator may have pressed something since.

def _expected(state, kind, run):
    """The run whose tractor should be here: the current one, or the next if that's over."""
    model = MODELS[kind]
    row = model.objects.filter(pk=run["run_id"]).first() if run["run_id"] else None
    if row is None or (not run["open"] and row.state in DONE | OUT):
        row = model.objects.filter(pk=_next_run_id(kind, state.event_id, run)).first()
    return row


def _is_engine_of(run, row, team_ids):
    kept = run["kept"] or {}
    return row.team_id in team_ids or (
        kept.get("run_id") == row.pk and kept["team_id"] in team_ids)


def _engine_team(run, row):
    """The team whose tractor was in this run, as far as we know."""
    for flag in run["flags"]:
        if flag.get("run_id") == row.pk and flag.get("detected_team_id"):
            return flag["detected_team_id"]
    kept = run["kept"] or {}
    return kept["team_id"] if kept.get("run_id") == row.pk else row.team_id


def _engine_seen(state, kind, run, data):
    """An engine is connected. Picks the expected run, or flags another team's engine."""
    team_ids = data["team_ids"]
    if not _auto(kind, run)["team"] or not team_ids:
        return
    row = _expected(state, kind, run)
    if row is None:
        return
    selected = row.pk == run["run_id"]
    if not run["open"] and run["last_team_id"] in team_ids and not (
            selected and row.team_id in team_ids):
        return  # it just ran, and hasn't left yet
    if _is_engine_of(run, row, team_ids):
        _drop_flags(run, row.pk)
        _select(kind, run, row)
        return
    team_id = team_ids[0]
    if any(f.get("run_id") == row.pk and f.get("detected_team_id") == team_id for f in run["flags"]):
        return
    _drop_flags(run, row.pk)
    team = Team.objects.filter(pk=team_id).first()
    run["flags"] = [*run["flags"], {
        "kind": "wrong_team", "run_id": row.pk, "expected_team_id": row.team_id,
        "detected_team_id": team_id, "detected_team_name": team.team_name if team else None,
        "since": time.time()}]


def _sled_pulling(state, kind, run, data):
    """The sled went from resetting or stopped to pulling."""
    if kind != "pull" or not _auto(kind, run)["start_stop"] or run["track"] == "running":
        return
    if not run["open"]:
        row = _expected(state, kind, run)
        if row and any(f.get("run_id") == row.pk for f in run["flags"]):
            # Another team's tractor is pulling before anyone dealt with its flag. It is
            # recorded under the expected team, which can be changed after, so nothing is lost.
            _select(kind, run, row)
    if run["run_id"] is None:
        raise Refused("No run is selected.")
    _start(state, kind, run, {})


def _sled_stopped(state, kind, run, data):
    """The sled has been stopped and still since `at`. It last pulled at `pulling_at`."""
    if kind != "pull" or not _auto(kind, run)["start_stop"] or run["track"] != "running":
        return
    if data["pulling_at"] <= (run["running_since"] or 0):
        raise Refused("The sled hasn't pulled since this run started.")
    _end("COMPLETED", kind, run, _current(state, kind, run, {}),
         at=max(data["at"], run["running_since"]))


def _engine_on(state, kind, run, data):
    """The engine is running, in a tractor of one of `team_ids`."""
    if kind != "durability" or not _auto(kind, run)["start_stop"] or run["run_id"] is None:
        return
    if run["open"]:
        # A run that an operator held or stopped is theirs to resume.
        if run["engine_hold"]:
            _start(state, kind, run, {})
        return
    row = _find(kind, run["run_id"], state.event_id)
    if row.state in UPCOMING and _is_engine_of(run, row, data["team_ids"]):
        _start(state, kind, run, {})


def _engine_off(state, kind, run, data):
    """The engine reports that it isn't turning. Losing its connection doesn't count."""
    if kind == "durability" and _auto(kind, run)["start_stop"] and run["track"] == "running":
        run.update(track="held", engine_hold=True)


def _first_pass(state, kind, run, data):
    """The tractor passed its first pylon at `at`. Starts the clock from then."""
    if (kind == "durability" and data["run_id"] == run["run_id"] and run["open"]
            and run["clock"].get("ready")):
        run["clock"] = {**FULL_CLOCK, "running": True, "as_of": min(data["at"], time.time())}


# Only sent by the website itself, never by a button.
FROM_SITE = {
    "first_pass": _first_pass,
    "clock_out": _clock_out,
    "engine_seen": _engine_seen,
    "sled_pulling": _sled_pulling,
    "sled_stopped": _sled_stopped,
    "engine_on": _engine_on,
    "engine_off": _engine_off,
}
ACTIONS = {
    "select_run": _select_run,
    "set_next": _set_next,
    "start": _start,
    "hold": _hold,
    "stop": _stop,
    "finish": _finish,
    "dnc": _dnc,
    "reopen": _reopen,
    "set_hook": _set_hook,
    "set_auto": _set_auto,
    "clear_flag": _clear_flag,
    "clock_start": _clock_start,
    "clock_stop": _clock_stop,
    "clock_reset": _clock_reset,
    "check_in": _check_in,
    "undo_check_in": _undo_check_in,
    "add_run": _add_run,
    "set_team": _set_team,
}


def _tidy(state, kind, run):
    """Drop what a change has made out of date."""
    if run["track"] != "held":
        run["engine_hold"] = False
    if run["flags"]:
        # A flag about a run that has started stays until someone deals with it. One
        # about a run still to come only matters while that run is expected.
        row = _expected(state, kind, run)
        to_come = set(MODELS[kind].objects.filter(
            pk__in=[f.get("run_id") for f in run["flags"]], state__in=UPCOMING | {SCRATCHED})
            .values_list("pk", flat=True)) - {row.pk if row else None}
        _drop_flags(run, *to_come)


def _summary(state, kind, run):
    """What the history compares before and after a change."""
    row = (MODELS[kind].objects.select_related("team").filter(pk=run["run_id"]).first()
           if run["run_id"] else None)
    return ({**{k: v for k, v in run.items() if k not in PRIVATE},
             "state": current_name(row.state) if row else None,
             "next_run_id": _next_run_id(kind, state.event_id, run)},
            row.team.team_name if row else "")


def _old_status(kind, run):
    """The run's status in the older messages: 1 for live, 0 for not live.

    performance_manager shows a held pull as not live, but keeps a held
    durability run live. This does the same.
    """
    return int(run["track"] == "running" or (run["track"] == "held" and kind != "pull"))


def act(kind, action, data, made_by, seen_seq=None, by_device=False, check=None):
    """Make one change, save its history and tell the live pages.

    Returns whether the live pages could be told. Raises Refused, or OutOfDate if
    `seen_seq` is given and isn't the latest. `check(run)` is called just before the
    change, while nothing else can change the state. If it returns False, there is
    nothing left to do. What it saves is undone if the change is refused.
    """
    if not isinstance(kind, str) or kind not in MODELS:
        raise Refused(f"event must be one of: {', '.join(MODELS)}.")
    change = {**ACTIONS, **(FROM_SITE if by_device else {})}.get(
        action if isinstance(action, str) else None)
    if change is None:
        raise Refused(f"action must be one of: {', '.join(ACTIONS)}.")

    LiveState.objects.get_or_create(pk=1)
    # durable: the live pages must only be told after this is really saved.
    with transaction.atomic(durable=True):
        # The lock makes changes happen one at a time.
        state = LiveState.objects.select_for_update().get(pk=1)
        if seen_seq is not None and seen_seq != state.seq:
            raise OutOfDate("Someone else changed this first. Check it and try again.")
        event_id = _active_event_id()
        if event_id is None:
            raise Refused("There is no active event.")
        if state.event_id != event_id:
            # A new event starts with nothing selected.
            state.event_id, state.runs = event_id, {}

        before = _run_of(state, kind)
        if check and not check(before):
            return True
        run = copy.deepcopy(before)
        old, _ = _summary(state, kind, before)
        # Actions on a run that needn't be the current one say which, and what changed.
        other = change(state, kind, run, data)
        _tidy(state, kind, run)
        new, team_name = _summary(state, kind, run)
        changed = [k for k in new if new[k] != old[k]]
        if not changed and not other:
            return True

        state.runs = {**state.runs, kind: run}
        state.seq += 1
        state.changed_at = time.time()
        state.save()
        row, was, now = other or (None, {}, {})
        StateChange.objects.create(
            seq=state.seq, event_id=event_id, kind=kind, action=action,
            run_id=row.pk if row else run["run_id"],
            team_name=row.team.team_name if row else team_name,
            old={**{k: old[k] for k in changed}, **was}, new={**{k: new[k] for k in changed}, **now},
            made_by=made_by, by_device=by_device)
        if ("hook_id" in changed or (kind == "pull" and action == "set_team")) and run["hook_id"]:
            # Up Next on the overlay follows the schedule that was published last.
            transaction.on_commit(
                lambda: recompute_pull_etas.delay(run["hook_id"]), robust=True)

        end = _runs_out_at(run["clock"]) if "clock" in changed else None
        if end:
            # A moment late, because a check before the end does nothing.
            transaction.on_commit(
                lambda: check_durability_clock.apply_async(
                    countdown=max(0, end - time.time()) + 0.5),
                robust=True)

    # A new team has to be told too, because the live pages get its name with the status.
    # So do who is next and what comes after, which the live API looks up again with it.
    relay = action in ("set_team", "add_run") or (
        kind != "pull" and "next_run_id" in changed) or (
        (run["run_id"], _old_status(kind, run)) != (before["run_id"], _old_status(kind, before)))
    return publish(kind if relay else None)


def current(kind):
    """(seq, run) as saved for one event. The run is None if nothing was set for it."""
    state = LiveState.objects.filter(pk=1).first()
    if state is None or kind not in state.runs or state.event_id != _active_event_id():
        return None, None
    return state.seq, _run_of(state, kind)


def live_periods(kind, run_id):
    """When a run was running or held, as (from, to) in Unix time. `to` is None if it still is."""
    periods, since = [], None
    for at, new in (StateChange.objects.filter(kind=kind, run_id=run_id)
                    .order_by("id").values_list("at", "new")):
        track = new.get("track")
        if track in ("running", "held") and since is None:
            since = at.timestamp()
        elif track == "stopped" and since is not None:
            periods.append((since, new.get("ended_at") or at.timestamp()))
            since = None
    return periods + ([(since, None)] if since is not None else [])


def count_laps(run_id, laps):
    """Save how many laps the current durability run has, and tell the live pages.

    This isn't an operator's change, so it adds no history and leaves `seq` alone.
    Otherwise each lap could get a press refused for being out of date.
    """
    with transaction.atomic(durable=True):
        state = LiveState.objects.select_for_update().get(pk=1)
        run = _run_of(state, "durability")
        if run["run_id"] != run_id or run["lap_count"] == laps:
            return
        run["lap_count"] = laps
        state.runs = {**state.runs, "durability": run}
        state.save(update_fields=["runs"])
    publish()


def check_clock():
    """Stop the durability clock if it has run out, and finish the run if that is on.

    A background task does this on time. Open run control pages also do, in case
    the task was lost.
    """
    state = LiveState.objects.filter(pk=1).first()
    end = _runs_out_at(_run_of(state, "durability")["clock"]) if state else None
    if end is None or end > time.time():
        return
    try:
        act("durability", "clock_out", {}, made_by="clock", by_device=True)
    except Refused:
        pass  # someone else was first, or the event is over


# ── Telling the live pages ─────────────────────────────────────────────────────

def publish(relay_kind=None):
    """Send the saved state to the live feed. Returns False if that failed.

    It holds the same lock as `act` and sends whatever is saved now, so when two
    changes come close together the older one can't be sent last.
    """
    ok = True
    with transaction.atomic():
        state = LiveState.objects.select_for_update().get(pk=1)
        body = json.dumps(message(state))
        try:
            r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                         socket_timeout=1, socket_connect_timeout=1)
            r.set(SNAPSHOT_KEY, body)
            r.publish(CHANNEL, body)
        except redis_lib.RedisError:
            logger.exception("Could not publish the run state")
            return False
        if relay_kind:
            ok = _send_old_status(relay_kind, _run_of(state, relay_kind), r)
    return ok


def _send_old_status(kind, run, r):
    """Also send the older status message, until every page and the app has moved over."""
    if run["run_id"] is None:
        return True
    payload = {"pull_id" if kind == "pull" else "run_id": run["run_id"],
               "status": _old_status(kind, run)}
    try:
        if kind == "durability":
            # Ingest sets these to 0 when they are missing, so keep the run's own.
            last = json.loads(r.get("dur:status:latest") or "{}")
            if last.get("run_id") == run["run_id"]:
                payload.update({k: last[k] for k in ("current_lap", "total_laps", "elapsed_time")
                                if k in last})
            clock = json.loads(r.get("dur:clock:latest") or "{}")
            if clock.get("run_id") == run["run_id"] and clock.get("lap_count") is not None:
                payload["current_lap"] = clock["lap_count"]
        requests.post(f"{settings.INGEST_URL}/api/ingest/{kind}/status", json=payload,
                      headers={"X-Ingest-Key": settings.INGEST_KEY}, timeout=2,
                      ).raise_for_status()
    except (requests.RequestException, redis_lib.RedisError, ValueError):
        logger.exception("Could not send the older %s status message", kind)
        return False
    return True
