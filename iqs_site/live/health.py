"""What has stopped working, and whether everything is ready for the event.

`report()` has two lists. `alerts` is what operators should hear about now, for every
operator page. `checks` is one line for each thing the event needs, for the page to
look at before the event. What the devices send is in the mega repo's
docs/spec/interfaces.md, and the requirements are H2 and H3 in docs/spec/components/website.md.

An alert is "bad" only if the live run needs that device. Otherwise it is "warn",
which only the sensors page shows. A device that has never reported isn't in use
yet, so it raises no alert. The check before the event does show it.

static/live/js/sensors.js has the same limits, for its cards.
"""
import time

import redis as redis_lib
from django.conf import settings

from . import devices, rules
from .models import LiveState

QUIET_S = 5  # a sensor silent for longer than this has stopped sending
LATE_S = 30  # a program checks in every 10 seconds
PYLON_LATE_S = 10  # a pylon reports every second
FORGET_S = 12 * 3600  # silent for longer: not in use today
RUN_MAX_S = 2 * 3600  # a feed that died mid-run leaves its run live behind
NEVER = float("inf")

# Must match SSE_app.py in the live API: the last status, its run ID field, the last info.
EVENTS = {
    "pull": ("pull:status:latest", "pull_id", "pull:info:latest"),
    "maneuverability": ("man:status:latest", "run_id", "man:info:latest"),
    "durability": ("dur:status:latest", "run_id", "dur:info:latest"),
}
DURING = {"pull": "during a pull", "maneuverability": "during a maneuverability run",
          "durability": "during a durability run"}

# id, name, last reading, stream of readings, program that sends them, events that need it, what to check
SENSORS = [
    ("sled", "Sled", "pull:data:latest", rules.SLED, "can_parse", ("pull",), "the sled's CAN cable"),
    ("engine", "Engine", "engine:data:latest", rules.ENGINE, "engine_decode", ("pull", "durability"),
     "the engine's diagnostic plug"),
    ("load_toad", "Load Toad", "load:toad:latest", "ingest:load_toad", "can_parse", ("durability",),
     "the Load Toad's CAN cable"),
]
DONGLE = ("man_dongle", "Maneuverability dongle", ("maneuverability",))
VIDEO = [
    ("camera_recorder", "Camera recorder", tuple(EVENTS)),
    ("gopro", "GoPro", ("pull",)),
    ("replay_1", "Replay 1", ()),
    ("replay_2", "Replay 2", ()),
    ("obs", "Stream OBS", ()),
    ("video_box", "Video box", ()),
]
PROGRAMS = ("can_parse", "engine_decode")
PYLONS = (1, 2, 3, 4)  # the durability course
# People with phones run the performance events. The rest is for the stream.
FOR_PHONES = ("sled", "engine", "load_toad", "man_dongle")


def ago(seconds):
    for limit, size, unit in ((90, 1, "s"), (5400, 60, "min"), (172800, 3600, "hours")):
        if seconds < limit:
            return f"{round(seconds / size)} {unit}"
    return f"{round(seconds / 86400)} days"


def _age(item):
    age = (item or {}).get("age_s")
    return NEVER if age is None else age


def _sentence(*words):
    return " ".join(w if w.endswith((".", "!", "?")) else f"{w}." for w in words if w)


def _live_events(r):
    """The events with a run on track now, and the name of each one's team."""
    state = LiveState.objects.filter(pk=1).first()
    live = {}
    for kind, (status_key, id_field, info_key) in EVENTS.items():
        status = devices._load(r.get(status_key)) or {}
        ts = status.get("ts")
        if status.get("status") != 1 or (isinstance(ts, (int, float)) and time.time() - ts > RUN_MAX_S):
            continue
        # The status calls a held durability run live, but its engine may be off on purpose.
        run = state.runs.get(kind, {}) if state else {}
        if run.get("run_id") == status.get(id_field) and run.get("track") in ("held", "stopped"):
            continue
        live[kind] = (devices._load(r.get(info_key)) or {}).get("team_name")
    return live


def _quiet(r, key, stream):
    """(seconds since the sensor's last reading, whether old readings are still arriving)."""
    ts = (devices._load(r.get(key)) or {}).get("ts")
    newest = r.xrevrange(stream, count=1)
    arrived = int(newest[0][0].split("-")[0]) / 1000 if newest else None
    # Readings carry the time they were taken. The arrival catches a clock that is ahead.
    times = [t for t in (ts, arrived) if isinstance(t, (int, float))]
    now = time.time()
    quiet = max(0, now - min(times)) if times else NEVER
    return quiet, quiet >= QUIET_S and arrived is not None and now - arrived < QUIET_S


def _camera_trouble(device, recording_needed):
    cameras = (device.get("details") or {}).get("cameras")
    cameras = [c for c in cameras if isinstance(c, dict)] if isinstance(cameras, list) else []
    off = [str(c.get("name")) for c in cameras if not c.get("connected")]
    idle = [str(c.get("name")) for c in cameras if c.get("connected") and not c.get("recording")]
    return _sentence(off and f"Not connected: {', '.join(off)}",
                     idle and recording_needed and f"Not recording: {', '.join(idle)}")


def _trouble(device, recording_needed=False):
    """What a device that checks in says is wrong, or ""."""
    return _sentence(not device.get("ok") and (device.get("message") or "It reports a problem"),
                     _camera_trouble(device, recording_needed))


def _pylon_trouble(pylon):
    status = pylon.get("sensor_status")
    return f"Its sensor says: {status}." if status and status != "OK" else ""


def _advice(check, program, item, catching_up):
    if catching_up:
        return "Only old readings arrive. It is catching up, or its computer's clock is wrong."
    if _age(item) == NEVER:
        return f"Check {check}, and that {program} is running."
    if _age(item) > LATE_S:
        return f"{program} has stopped checking in too, so check its computer and network first."
    if not item.get("ok"):
        return _sentence(f"{program} says: {item.get('message') or 'something is wrong'}")
    return f"{program} is still running, so check {check} first."


def _alerts(live, quiet, found, pylons, engines):
    out = []

    def add(alert_id, level, title, text, age_s=None, phones=False):
        out.append({"id": alert_id, "level": level, "title": title, "text": text,
                    "age_s": age_s, "phones": phones})

    def needed(events):
        return next((kind for kind in events if kind in live), None)

    for sensor, name, _, _, program, events, check in SENSORS:
        now, (silent, catching_up) = needed(events), quiet[sensor]
        if not now or silent < QUIET_S or silent == NEVER:
            continue
        text, phones = _advice(check, program, found.get(program), catching_up), sensor in FOR_PHONES
        if silent > FORGET_S:
            add(sensor, "warn", f"{name} has sent nothing today", text, phones=phones)
        else:
            add(sensor, "bad", f"{name} stopped sending {DURING[now]}", text, round(silent, 1), phones)

    for kind, team in live.items():
        e = engines[kind]
        # Run control has its own warning for this, with buttons to settle it.
        if e and e.get("expected") is False and _age(e) < LATE_S:
            add(f"wrong_engine_{kind}", "bad", f"Wrong engine for this {'pull' if kind == 'pull' else 'run'}",
                f"Serial {e['serial']} belongs to {e['team_name']}{f', not {team}' if team else ''}.")

    known = [DONGLE, *VIDEO, *((p, p, ()) for p in PROGRAMS)]
    known += [(d, d, ()) for d in found if d not in {k[0] for k in known} and not d.startswith("pylon")]
    checked = [(f"pylon_{p['pylon_id']}", f"Pylon {p['pylon_id']}", ("durability",), p, PYLON_LATE_S,
                _pylon_trouble(p)) for p in pylons]
    for device, name, events in known:
        if device in found:
            checked.append((device, name, events, found[device], LATE_S,
                            _trouble(found[device], recording_needed=bool(live))))
    for device, name, events, item, late_s, trouble in checked:
        age, now = _age(item), needed(events)
        phones = device in FOR_PHONES or device.startswith("pylon_")
        if age > FORGET_S:
            continue
        level = "bad" if now else "warn"
        if age > late_s:
            add(device, level, f"{name} stopped checking in{f' {DURING[now]}' if now else ''}",
                "Check its power and network." if now or not events else
                f"Not needed right now, but {' and '.join(events)} needs it. Check its power and network.",
                age, phones)
        elif trouble:
            add(device, level, f"{name} needs attention", trouble, phones=phones)
    return sorted(out, key=lambda a: a["level"] != "bad")


def _checks(quiet, found, pylons):
    out = []

    def add(group, check_id, name, problem, fine):
        out.append({"id": check_id, "name": name, "group": group, "ok": not problem,
                    "reason": problem or fine})

    def device(group, device_id, name, item, late_s=LATE_S, trouble=""):
        age = _age(item)
        if age == NEVER:
            problem = "It has never checked in. Check that it is on and has been set up."
        elif age > late_s:
            problem = f"Last heard from {ago(age)} ago. Check its power and network."
        else:
            problem = trouble
        add(group, device_id, name, problem, "Checking in.")

    for sensor, name, _, _, program, _, check in SENSORS:
        silent, catching_up = quiet[sensor]
        item = found.get(program)
        problem = ""
        if silent >= QUIET_S:
            last = "No readings yet." if silent == NEVER else f"No new readings for {ago(silent)}."
            problem = f"{last} {_advice(check, program, item, catching_up)}"
            if sensor == "engine":
                problem += " A tractor has to be connected and running."
        elif item and _age(item) <= LATE_S and not item.get("ok"):
            problem = _advice(check, program, item, False)
        add("Track", sensor, name, problem, "Readings are arriving.")

    by_id = {p["pylon_id"]: p for p in pylons}
    for n in sorted({*PYLONS, *(n for n, p in by_id.items() if _age(p) < FORGET_S)}):
        pylon = by_id.get(n)
        device("Track", f"pylon_{n}", f"Pylon {n}", pylon, PYLON_LATE_S, _pylon_trouble(pylon or {}))
    for group, items in (("Track", [DONGLE]), ("Cameras and stream", VIDEO)):
        for device_id, name, _ in items:
            item = found.get(device_id)
            device(group, device_id, name, item, trouble=_trouble(item) if item else "")

    add("Website", "rules", "Automatic run rules",
        "" if rules.is_alive() else "The server isn't following the sled and engines, so runs have to be started by hand.",
        "The server is following the sled and engines.")

    known = {DONGLE[0], *(v[0] for v in VIDEO), *PROGRAMS}
    for device_id, item in found.items():
        if device_id not in known and not device_id.startswith("pylon") and _age(item) < FORGET_S:
            device("Other devices", device_id, device_id, item, trouble=_trouble(item))
    return out


def report():
    r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                 socket_timeout=2, socket_connect_timeout=2)
    found, pylons = devices.check_ins(r)
    found = {d["device"]: d for d in found}
    quiet = {sensor: _quiet(r, key, stream) for sensor, _, key, stream, *_ in SENSORS}
    return {"alerts": _alerts(_live_events(r), quiet, found, pylons, devices._engines(r)),
            "checks": _checks(quiet, found, pylons)}
