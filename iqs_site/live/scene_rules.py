"""Changes the scene in the stream OBS by itself during a pull.

The rules are the ones the ROS `automation` node used: one scene while a pull waits to
start, one from its start, and one once the sled is far enough down the track. It acts
only when a pull gets to the next of these, so a scene an operator picks in between
stays until then.
"""
import logging

import redis as redis_lib

from . import scenes
from .models import SceneRule

logger = logging.getLogger(__name__)

WAITING, START, FAR = "waiting", "start", "far"
UNKNOWN = "unknown"     # running when we came in
STEPS = {WAITING: "waiting_scene", START: "start_scene", FAR: "far_scene"}
MADE_BY = "automatic"
# A distance that jumps around the limit must not switch back and forth. A sled that
# goes back this much further is starting over.
BACK_FT = 20


class SceneRules:
    """Told about every run state message and sled reading, in the order they come."""

    def __init__(self):
        self.pull = {}
        self.at = None      # (run_id, step) that was acted on last

    def on_state(self, message):
        self.pull = message.get("pull") or {}
        run_id, state = self.pull.get("run_id"), self.pull.get("state")
        if run_id is None:
            return
        if state == "RUNNING":
            # Not after a hold or when it is reopened: then the pull is where it was.
            if self.at is None:
                self.at = (run_id, UNKNOWN)
            elif self.at[0] != run_id or self.at[1] == WAITING:
                self._reach(run_id, START)
        elif state in ("SCHEDULED", "CHECKED_IN", "ON_DECK"):
            self._reach(run_id, WAITING)

    def on_sled(self, reading):
        run_id, distance = self.pull.get("run_id"), reading.get("distance")
        # Readings are tagged with the pull they belong to, so the last pull's are left out.
        if (self.pull.get("state") != "RUNNING" or self.pull.get("track") != "running"
                or reading.get("pull_id") != run_id or not isinstance(distance, (int, float))):
            return
        limit = settings().distance_ft
        if distance > limit:
            self._reach(run_id, FAR)
        elif distance < limit - BACK_FT:
            self._reach(run_id, START)

    def _reach(self, run_id, step):
        before, self.at = self.at, (run_id, step)
        # When this program has just started, the scene is up to the operator until the next step.
        if before is None or before in ((run_id, step), (run_id, UNKNOWN)):
            return
        rule = settings()
        scene = getattr(rule, STEPS[step])
        if not rule.on or not scene:
            return
        try:
            scenes.change(scene, MADE_BY)
        except scenes.Refused as e:
            logger.warning("Automatic scene %s: %s", scene, e)
        except redis_lib.RedisError:
            logger.exception("Automatic scene %s", scene)


def settings():
    return SceneRule.objects.filter(pk=1).first() or SceneRule()


def report():
    rule = settings()
    return {k: getattr(rule, k) for k in ("on", "distance_ft", *STEPS.values(), "changed_by")}


def save(data, made_by):
    """Change any of the settings. Raises scenes.Refused if one of them can't be right."""
    if not isinstance(data, dict):
        raise scenes.Refused("Expected a JSON object.")
    new = {}
    for name, value in data.items():
        if name == "on" and isinstance(value, bool):
            new[name] = value
        elif name in STEPS.values() and isinstance(value, str) and len(value) <= 255:
            new[name] = value
        elif (name == "distance_ft" and isinstance(value, (int, float)) and not isinstance(value, bool)
                and 1 <= value <= 1000):
            new[name] = value
        elif name == "distance_ft":
            raise scenes.Refused("The distance has to be from 1 to 1000 ft.")
        else:
            raise scenes.Refused(f"{name} can't be set to that.")
    SceneRule.objects.update_or_create(pk=1, defaults={**new, "changed_by": made_by})
