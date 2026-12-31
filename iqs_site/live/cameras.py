"""Which cameras follow the sled, and which joystick moves which camera or replay.

camera_control, in ASABE_IQS_Livestream, keeps these on site, because operators change
them there too. So this only passes on changes, over the live API's control feed, and
shows what is really set from camera_control's check-in. The key names must match
SSE_app.py in the live API; the messages are in the mega repo's docs/spec/interfaces.md.
"""
import json
import time

from .scenes import Refused, _load, _redis

DEVICE = "camera_control"
CHANNEL = "control:camera"
SNAPSHOT_KEY = "control:camera:latest"
COUNTER_KEY = "control:camera:id"
LATE_S = 30     # it checks in every 10 seconds


def report(r=None):
    """`control` is camera control's last check-in, and `asked` the last change made here."""
    r = r or _redis()
    return {"control": _load(r.hget("device:status:latest", DEVICE)),
            "asked": _load(r.get(SNAPSHOT_KEY))}


def change(wanted, made_by):
    """Ask for {"tracking": {"camera_1": true}} or {"joysticks": {"joy_1": "camera_2"}}, or
    both. None takes a joystick off whatever it moves. Returns the number of the request."""
    r = _redis()
    control = report(r)["control"]
    if not control or control["age_s"] > LATE_S:
        raise Refused("Camera control isn't connected to the website.")
    details = control.get("details") or {}
    targets = {t["target"]: t for t in details.get("targets") or []}
    names = {j["name"] for j in details.get("joysticks") or []}

    parts = [wanted.get(k) or {} for k in ("tracking", "joysticks")] if isinstance(wanted, dict) else []
    if not any(parts) or not all(isinstance(p, dict) for p in parts):
        raise Refused("Nothing to change.")
    tracking, joysticks = parts
    for target, on in tracking.items():
        camera = targets.get(target)
        if not camera or "tracking" not in camera or not isinstance(on, bool):
            raise Refused("There is no such camera.")
        if on and not camera.get("can_track"):
            raise Refused(f"{camera['name']} can't track: {camera.get('why_not')}.")
    for name, target in joysticks.items():
        if name not in names:
            raise Refused("There is no such joystick.")
        if target is not None and (not isinstance(target, str) or target not in targets):
            raise Refused("There is no such camera or replay.")

    request_id = r.incr(COUNTER_KEY)
    body = json.dumps({"id": request_id, "tracking": tracking, "joysticks": joysticks,
                       "by": made_by, "ts": time.time()})
    r.set(SNAPSHOT_KEY, body)
    r.publish(CHANNEL, body)
    return request_id
