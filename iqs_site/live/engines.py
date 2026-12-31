"""Which tractor each engine is on, and the engines that devices report.

`engines` and `tractor_engines` are older tables that the live API also reads, to
tell a device which team its engine belongs to. An engine's newest row in
`tractor_engines` is the tractor it's on. Only the columns named here are known, so
this uses plain SQL and leaves `time` to the database, as the on-site engine_manager
did.
"""
import json
import time

import redis as redis_lib
from django.conf import settings
from django.db import connection, transaction

from events.models import EditLog, Event, Tractor, TractorEvent

# Must match SSE_app.py in the live API. Each engine is reported every 10 seconds.
STREAM = "ingest:engine:serial"
REPORTS_TO_CHECK = 1000  # about an hour with an engine at all three events


class Refused(Exception):
    """The engine can't be assigned. The text is shown to the operator."""


def _clean(serial):
    return serial.strip(" \0")


def _key(serial):
    # The database ignores case when the live API looks an engine up.
    return _clean(serial).casefold()


def _active_event():
    return Event.objects.filter(event_active=True).order_by("event_id")


def _tractors(event):
    """The tractors at an event. One can be there for more than one team."""
    tractors = {}
    for te in (TractorEvent.objects.filter(event=event).select_related("team", "tractor")
               .order_by("team__team_name", "tractor__tractor_name")):
        t = tractors.setdefault(te.tractor_id, {
            "tractor_id": te.tractor_id, "name": str(te.tractor), "teams": []})
        t["teams"].append(f"{te.team.team_name} ({te.team.team_number})")
    return tractors


def _assigned():
    """{key: (serial, tractor_id)} for every engine that has been on a tractor."""
    with connection.cursor() as c:
        c.execute(
            "SELECT e.ecu_serial_number, te.tractor_id FROM engines e "
            "JOIN tractor_engines te ON te.engine_id = e.engine_id AND te.time = "
            "(SELECT MAX(x.time) FROM tractor_engines x WHERE x.engine_id = e.engine_id) "
            "WHERE e.ecu_serial_number IS NOT NULL")
        return {_key(serial): (_clean(serial), tractor_id) for serial, tractor_id in c.fetchall()}


def _seen():
    """{key: the last report} for the engines reported lately."""
    r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    now = time.time()
    seen = {}
    for _, fields in r.xrevrange(STREAM, count=REPORTS_TO_CHECK):  # newest first
        try:
            report = json.loads(fields["data"])
            key = _key(report["serial"])
            if key not in seen:
                seen[key] = {"serial": _clean(report["serial"]), "location": report["location"],
                             "age_s": round(max(0, now - report["ts"]), 1)}
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return seen


def report():
    """The engines seen lately or on a tractor at the active event, and those tractors."""
    event = _active_event().first()
    tractors = _tractors(event) if event else {}
    assigned = _assigned()
    seen = _seen()
    # An engine last on a tractor that isn't here, such as last year's, has to be assigned again.
    away = Tractor.objects.in_bulk({
        assigned[key][1] for key in seen if key in assigned and assigned[key][1] not in tractors})

    engines = []
    for key in seen.keys() | {k for k, (_, tractor_id) in assigned.items() if tractor_id in tractors}:
        serial, tractor_id = assigned.get(key, (None, None))
        last = seen.get(key, {})
        engines.append({
            "serial": serial or last["serial"],
            "tractor_id": tractor_id if tractor_id in tractors else None,
            "last_tractor": str(away[tractor_id]) if tractor_id in away else None,
            "location": last.get("location"),
            "age_s": last.get("age_s"),
        })
    return {
        "event_id": event.pk if event else None,
        "engines": sorted(engines, key=lambda e: e["serial"]),
        "tractors": list(tractors.values()),
    }


def assign(serial, tractor_id, user):
    """Put an engine on a tractor at the active event, adding the engine if it's new."""
    serial = _clean(serial)
    if not serial:
        raise Refused("The engine's serial is missing.")
    with transaction.atomic(), connection.cursor() as c:
        # The lock makes assignments happen one at a time, so an engine isn't added twice.
        event = _active_event().select_for_update().first()
        if event is None:
            raise Refused("There is no active event.")
        tractor = Tractor.objects.filter(pk=tractor_id, tractor_events__event=event).first()
        if tractor is None:
            raise Refused("That tractor isn't at this event.")

        old_id = _assigned().get(_key(serial), (None, None))[1]
        if old_id == tractor.pk:
            return
        c.execute("SELECT engine_id FROM engines WHERE ecu_serial_number = %s ORDER BY engine_id", [serial])
        found = c.fetchone()
        if found:
            engine_id = found[0]
        else:
            c.execute("INSERT INTO engines (ecu_serial_number) VALUES (%s)", [serial])
            engine_id = c.lastrowid
        c.execute("INSERT INTO tractor_engines (engine_id, tractor_id, event_id) VALUES (%s, %s, %s)",
                  [engine_id, tractor.pk, event.pk])
        old = Tractor.objects.filter(pk=old_id).first()
        EditLog.objects.create(
            user=user, entity_type="engine", tractor=tractor, field_name=f"engine {serial}"[:100],
            old_value=str(old) if old else None, new_value=str(tractor))
