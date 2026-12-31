"""What the on-site devices last said about themselves.

The live API saves this in Redis and keeps it off the public feed. The key names
must match SSE_app.py there; the messages are in the mega repo's
docs/spec/interfaces.md.
"""
import json
import time

import redis as redis_lib
from django.conf import settings

from devices.models import SiteDevice

LOCATIONS = ("pull", "maneuverability", "durability")
PASSES_TO_CHECK = 200  # enough to find the last pass of each pylon


def _load(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _aged(item):
    """Ages are in seconds, so a screen with a wrong clock still shows them right."""
    ts = item.pop("ts", None)
    item["age_s"] = round(max(0, time.time() - ts), 1) if isinstance(ts, (int, float)) else None
    return item


def _engines(r):
    serials = {place: _load(r.get(f"engine:serial:{place}:latest")) for place in LOCATIONS}
    return {place: _aged(serial) if serial else None for place, serial in serials.items()}


def engines():
    """The last engine seen at each location. Empty if Redis can't be read."""
    try:
        return _engines(redis_lib.Redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_timeout=1, socket_connect_timeout=1))
    except redis_lib.RedisError:
        return {}


def check_ins(r):
    """The last check-in of each device, and the last report of each pylon."""
    def all_in(key, field):
        return sorted((_aged(d) for d in map(_load, r.hgetall(key).values()) if d),
                      key=lambda d: d[field])

    return all_in("device:status:latest", "device"), all_in("pylon:status:latest", "pylon_id")


def addresses(r):
    """Where every program and camera is on the venue's network. A fixed address goes before
    one that was found, as in the live API's reply to a check-in."""
    said = {name: _aged(place) for name, place in
            ((name, _load(raw)) for name, raw in r.hgetall("site:addresses").items()) if place}
    out = [{"name": name, "ip": s.get("ip"), "port": s.get("port"), "camera": False, "fixed": False,
            "by": None, "age_s": s["age_s"]}
           for name, s in said.items() if "mac" not in s]
    for d in SiteDevice.objects.all():
        s = said.get(d.name, {})
        if d.mac and s.get("mac") != d.mac:     # it was replaced by another camera
            s = {}
        out = [o for o in out if o["name"] != d.name]
        out.append({"name": d.name, "ip": d.ip or s.get("ip"), "port": s.get("port"), "camera": bool(d.mac),
                    "fixed": bool(d.ip), "by": None if d.ip else s.get("by"),
                    "age_s": None if d.ip else s.get("age_s")})
    return sorted(out, key=lambda o: (not o["camera"], o["name"]))


def report():
    r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

    last_pass = {}
    for _, fields in r.xrevrange("ingest:pylon:pass", count=PASSES_TO_CHECK):
        p = _load(fields.get("data"))
        if p and p.get("pylon_id") not in last_pass:
            last_pass[p["pylon_id"]] = _aged({"ts": p.get("ts"), "distance_cm": p.get("distance_cm")})

    found, pylons = check_ins(r)
    for p in pylons:
        p["light"] = (_load(r.get(f"pylon:{p['pylon_id']}:light")) or {}).get("color")
        p["last_pass"] = last_pass.get(p["pylon_id"])

    return {
        "devices": found,
        "pylons": pylons,
        "engines": _engines(r),
        "addresses": addresses(r),
    }


def replay(n):
    """What replay 1 or 2 shows right now, and which overlay cards it has on."""
    r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    clock = _load(r.get(f"replay:{n}:clock:latest"))
    if clock:
        # As an age, so the producer's preview is right even if its clock is wrong.
        clock["age_s"] = round(max(0, time.time() - clock["ts"]), 3)
    return {"clock": clock, "cards": _load(r.get(f"replay:{n}:toggle:latest")) or {}}
