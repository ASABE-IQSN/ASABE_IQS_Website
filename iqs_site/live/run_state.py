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
from django.utils import timezone

from events.models import DurabilityRun, Event, Hook, ManeuverabilityRun, Pull
from events.run_states import DNC, DONE, OUT, UPCOMING, current_name
from events.tasks import recompute_pull_etas

from .models import LiveState, StateChange

logger = logging.getLogger(__name__)

MODELS = {
    "pull": Pull,
    "maneuverability": ManeuverabilityRun,
    "durability": DurabilityRun,
}
# What can be switched between auto and manual. Manual until there are auto rules.
AUTO_ITEMS = {
    "pull": ("team", "start_stop"),
    "maneuverability": ("team",),
    "durability": ("team", "start_stop", "finish"),
}
EMPTY = {
    "run_id": None,
    "hook_id": None,  # pulls only
    "track": "stopped",  # running, held or stopped
    "open": False,  # started and not finished yet, even if the track is stopped
    "started_at": None,
    "ended_at": None,
    "auto": {},
    "flags": [],
}

# Must match SSE_app.py in the live API.
CHANNEL = "run:state"
SNAPSHOT_KEY = "run:state:latest"


class Refused(Exception):
    """The change isn't allowed. The text is shown to the operator."""


class OutOfDate(Refused):
    """Someone else changed the state first."""


def _run_of(state, kind):
    return {**copy.deepcopy(EMPTY), **state.runs.get(kind, {})}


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
            "auto": {item: run["auto"].get(item, False) for item in AUTO_ITEMS[kind]},
        }
        if kind == "pull":
            section["hook_id"] = run["hook_id"]
        if kind == "durability":
            # Still kept on site (dur_clock on the live feed), not here.
            section["lap_count"] = section["clock"] = None
        if staff:
            section["flags"] = run["flags"]
            section["open"] = run["open"]
        out[kind] = section
    return out


def run_lists():
    """Every hook and run of the active event, in run order, for run control."""
    event = Event.objects.filter(event_active=True).first()
    out = {"event_name": event.event_name if event else None, "hooks": [], "runs": {}}
    for kind, model in MODELS.items():
        fields = ["pk", "state", "run_order", "team__team_name", "team__team_number"]
        if kind == "pull":
            fields.append("hook_id")
        out["runs"][kind] = [
            {"run_id": row["pk"], "state": current_name(row["state"]),
             "run_order": row["run_order"], "team_name": row["team__team_name"],
             "team_number": row["team__team_number"], "hook_id": row.get("hook_id")}
            for row in model.objects.filter(event=event).order_by("run_order", "pk").values(*fields)
        ] if event else []
    if event:
        out["hooks"] = [
            {"hook_id": pk, "name": name or f"Hook {pk}"}
            for pk, name in Hook.objects.filter(event=event).order_by("start_time", "pk")
            .values_list("pk", "hook_name")]
    return out


# ── Changing ───────────────────────────────────────────────────────────────────

def _save_row(row, state, **fields):
    row.state = state
    row.updated_at = timezone.now()
    row.updated_by_source = "website"
    for name, value in fields.items():
        setattr(row, name, value)
    row.save(update_fields=["state", "updated_at", "updated_by_source", *fields])


def _first_start(kind, row):
    """When a run that is over first started, so reopening it keeps its start."""
    for new in (StateChange.objects.filter(kind=kind, run_id=row.pk)
                .order_by("-id").values_list("new", flat=True)):
        if new.get("started_at"):
            return new["started_at"]
    return getattr(row, "start_time", None)


def _select(kind, run, row):
    if run["run_id"] == row.pk:
        return
    if run["open"]:
        raise Refused("Finish the current run or mark it DNC first.")
    over = row.state in DONE | DNC
    run.update(run_id=row.pk, track="stopped", flags=[], ended_at=None,
               started_at=_first_start(kind, row) if over else None)
    if kind == "pull":
        run["hook_id"] = row.hook_id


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
    run["track"] = "running"


def _reopen(state, kind, run, data):
    row = _find(kind, data.get("run_id", run["run_id"]), state.event_id)
    _select(kind, run, row)
    if run["open"] or row.state not in DONE | DNC:
        raise Refused("Only a run that is over can be reopened.")
    _check_track_free(kind, state)
    run.update(open=True, track="running", ended_at=None,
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


def _end(state_name, kind, run, row):
    fields = {}
    if run["open"]:
        run.update(open=False, track="stopped", ended_at=time.time())
        if kind == "pull":
            fields["end_time"] = int(run["ended_at"])
    _save_row(row, state_name, **fields)


def _finish(state, kind, run, data):
    _end("COMPLETED", kind, run, _current(state, kind, run, data))


def _dnc(state, kind, run, data):
    row = _current(state, kind, run, data, must_be_open=False)
    if not run["open"] and row.state in DONE | OUT:
        raise Refused("This run is already over.")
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
    # One run on deck at a time. performance_manager does the same.
    for other in _upcoming(kind, state.event_id, run).filter(state="ON_DECK").exclude(pk=row.pk):
        _save_row(other, "CHECKED_IN")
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
    run.update({**copy.deepcopy(EMPTY), "auto": run["auto"], "hook_id": hook_id})


def _set_auto(state, kind, run, data):
    item, value = data.get("item"), data.get("value")
    if item not in AUTO_ITEMS[kind]:
        raise Refused(f"item must be one of: {', '.join(AUTO_ITEMS[kind])}.")
    if type(value) is not bool:
        raise Refused("value must be true or false.")
    run["auto"] = {**run["auto"], item: value}


def _clear_flag(state, kind, run, data):
    run["flags"] = [f for f in run["flags"] if f["kind"] != data.get("kind")]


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
}


def _summary(state, kind, run):
    """What the history compares before and after a change."""
    row = (MODELS[kind].objects.select_related("team").filter(pk=run["run_id"]).first()
           if run["run_id"] else None)
    return ({**{k: v for k, v in run.items() if k != "open"},
             "state": current_name(row.state) if row else None,
             "next_run_id": _next_run_id(kind, state.event_id, run)},
            row.team.team_name if row else "")


def _old_status(kind, run):
    """The run's status in the older messages: 1 for live, 0 for not live.

    performance_manager shows a held pull as not live, but keeps a held
    durability run live. This does the same.
    """
    return int(run["track"] == "running" or (run["track"] == "held" and kind != "pull"))


def act(kind, action, data, made_by, seen_seq=None, by_device=False):
    """Make one change, save its history and tell the live pages.

    Returns whether the live pages could be told. Raises Refused, or OutOfDate if
    `seen_seq` is given and isn't the latest.
    """
    if not isinstance(kind, str) or kind not in MODELS:
        raise Refused(f"event must be one of: {', '.join(MODELS)}.")
    if not isinstance(action, str) or action not in ACTIONS:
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
        run = copy.deepcopy(before)
        old, _ = _summary(state, kind, before)
        ACTIONS[action](state, kind, run, data)
        new, team_name = _summary(state, kind, run)
        changed = [k for k in new if new[k] != old[k]]
        if not changed:
            return True

        state.runs = {**state.runs, kind: run}
        state.seq += 1
        state.changed_at = time.time()
        state.save()
        StateChange.objects.create(
            seq=state.seq, event_id=event_id, kind=kind, action=action,
            run_id=run["run_id"], team_name=team_name,
            old={k: old[k] for k in changed}, new={k: new[k] for k in changed},
            made_by=made_by, by_device=by_device)
        if "hook_id" in changed and run["hook_id"]:
            # Up Next on the overlay follows the schedule that was published last.
            transaction.on_commit(
                lambda: recompute_pull_etas.delay(run["hook_id"]), robust=True)

    relay = (run["run_id"], _old_status(kind, run)) != (before["run_id"], _old_status(kind, before))
    return publish(kind if relay else None)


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
        requests.post(f"{settings.INGEST_URL}/api/ingest/{kind}/status", json=payload,
                      headers={"X-Ingest-Key": settings.INGEST_KEY}, timeout=2,
                      ).raise_for_status()
    except (requests.RequestException, redis_lib.RedisError, ValueError):
        logger.exception("Could not send the older %s status message", kind)
        return False
    return True
