"""Changing the scene in the stream OBS.

A program beside OBS (obs_control, in ASABE_IQS_Livestream) hears about a change on
the live API's control feed. What OBS really shows comes back in its check-in. The
key names must match SSE_app.py in the live API; the messages are in the mega repo's
docs/spec/interfaces.md.
"""
import json
import time

import redis as redis_lib
from django.conf import settings

DEVICE = "obs"
TARGET = "stream"
CHANNEL = "control:scene"
SNAPSHOT_KEY = "control:scene:latest"
COUNTER_KEY = "control:scene:id"


class Refused(Exception):
    """The change isn't possible. Says why, in words for the operator."""


def _redis():
    return redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                    socket_timeout=2, socket_connect_timeout=2)


def _load(raw):
    """A saved message, with its age in seconds instead of its time."""
    try:
        item = json.loads(raw)
        item["age_s"] = round(max(0, time.time() - item.pop("ts")), 1)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return item


def report(r=None):
    """`obs` is the last check-in from beside OBS, and `asked` the last change made here."""
    r = r or _redis()
    return {"obs": _load(r.hget("device:status:latest", DEVICE)),
            "asked": _load(r.get(SNAPSHOT_KEY))}


def change(scene, made_by):
    """Ask OBS for another scene. Returns the number of the request."""
    r = _redis()
    details = (report(r)["obs"] or {}).get("details") or {}
    scenes = details.get("scenes") or []
    if not scenes:
        raise Refused("OBS isn't connected to the website.")
    if scene not in scenes:
        raise Refused("OBS has no scene with that name.")
    request_id = r.incr(COUNTER_KEY)
    body = json.dumps({"id": request_id, "target": TARGET, "scene": scene,
                       "by": made_by, "ts": time.time()})
    r.set(SNAPSHOT_KEY, body)
    r.publish(CHANNEL, body)
    return request_id
