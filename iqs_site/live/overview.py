"""What the overview page can't get from the live feed: the scene, the cameras, both
replays, and how many fan submissions wait. The runs come from run_state.py.

The key names must match SSE_app.py in the live API; the messages are in the mega
repo's docs/spec/interfaces.md.
"""
from engagement.models import CrowdSubmission

from . import devices, scenes

DEVICES = ("camera_recorder", "gopro", "camera_control", "replay_1", "replay_2")


def report():
    r = scenes._redis()
    found = {d["device"]: d for d in devices.check_ins(r)[0]}
    return {
        **scenes.report(r),
        "devices": {name: found.get(name) for name in DEVICES},
        "replays": [scenes._load(r.get(f"replay:{n}:clock:latest")) for n in (1, 2)],
        "submissions": CrowdSubmission.objects.filter(status="pending").count(),
    }
