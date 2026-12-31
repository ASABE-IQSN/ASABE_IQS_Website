"""What the on-site devices last said about themselves.

The live API saves this in Redis and keeps it off the public feed. The key names
must match SSE_app.py there; the messages are in the mega repo's
docs/spec/interfaces.md.
"""
import json
import time

import redis as redis_lib
from django.conf import settings

LOCATIONS = ("pull", "maneuverability", "durability")
PASSES_TO_CHECK = 200  # enough to find the last pass of each pylon


def _load(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def report():
    """Ages are in seconds, so a screen with a wrong clock still shows them right."""
    r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    now = time.time()

    def aged(item):
        ts = item.pop("ts", None)
        item["age_s"] = round(max(0, now - ts), 1) if isinstance(ts, (int, float)) else None
        return item

    def all_in(key):
        return [aged(d) for d in map(_load, r.hgetall(key).values()) if d]

    last_pass = {}
    for _, fields in r.xrevrange("ingest:pylon:pass", count=PASSES_TO_CHECK):
        p = _load(fields.get("data"))
        if p and p.get("pylon_id") not in last_pass:
            last_pass[p["pylon_id"]] = aged({"ts": p.get("ts"), "distance_cm": p.get("distance_cm")})

    pylons = sorted(all_in("pylon:status:latest"), key=lambda p: p["pylon_id"])
    for p in pylons:
        p["light"] = (_load(r.get(f"pylon:{p['pylon_id']}:light")) or {}).get("color")
        p["last_pass"] = last_pass.get(p["pylon_id"])

    engines = {}
    for location in LOCATIONS:
        serial = _load(r.get(f"engine:serial:{location}:latest"))
        engines[location] = aged(serial) if serial else None

    return {
        "devices": sorted(all_in("device:status:latest"), key=lambda d: d["device"]),
        "pylons": pylons,
        "engines": engines,
    }


def replay(n):
    """What replay 1 or 2 shows right now, and which overlay cards it has on."""
    r = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    clock = _load(r.get(f"replay:{n}:clock:latest"))
    if clock:
        # As an age, so the producer's preview is right even if its clock is wrong.
        clock["age_s"] = round(max(0, time.time() - clock["ts"]), 3)
    return {"clock": clock, "cards": _load(r.get(f"replay:{n}:toggle:latest")) or {}}
