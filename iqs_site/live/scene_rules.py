"""Changes the scene in the stream OBS by itself during a pull.

The rules are the ones the ROS `automation` node used: one scene while a pull waits to
start, one from its start, and one once the sled is far enough down the track. It acts
only when a pull gets to the next of these, so a scene an operator picks in between
stays until then.

`python manage.py follow_reports` runs it, together with the run rules in live/rules.py.
"""
import json
import logging
import time

import redis as redis_lib
from django.conf import settings
from django.db import Error, close_old_connections, connection

from . import rules, run_state, scenes
from .models import SceneRule

logger = logging.getLogger(__name__)

WAITING, START, FAR = "waiting", "start", "far"
UNKNOWN = "unknown"     # running when we came in
STEPS = {WAITING: "waiting_scene", START: "start_scene", FAR: "far_scene"}
MADE_BY = "automatic"
# A distance that jumps around the limit must not switch back and forth. A sled that
# goes back this much further is starting over.
BACK_FT = 20
LOOK_S = 0.2        # how often to look at the run state and the settings
LOOK_AGAIN_S = 5    # after that failed


class SceneRules:
    """A follower for rules.follow. Errors stay in here, or they would stop the run rules too."""

    def __init__(self):
        self.redis = None
        self.look_at = 0
        self.rule = SceneRule()
        self.pull = {}
        self.at = None      # (run_id, step) that was acted on last

    def tick(self):
        """Look at what operators did. It is saved in Redis for each change, so that is cheap."""
        if time.monotonic() < self.look_at:
            return
        self.look_at = time.monotonic() + LOOK_S
        try:
            self.redis = self.redis or redis_lib.Redis.from_url(
                settings.REDIS_URL, decode_responses=True, socket_timeout=1, socket_connect_timeout=1)
            state = json.loads(self.redis.get(run_state.SNAPSHOT_KEY) or "{}")
            close_old_connections()
            self.rule = load()
        except (redis_lib.RedisError, Error, ValueError):
            logger.exception("Could not look at the run state for automatic scenes")
            connection.close()
            self.look_at = time.monotonic() + LOOK_AGAIN_S
            return
        self.on_state(state)

    def take(self, stream, payload):
        ts = payload.get("ts")
        if stream == rules.SLED and isinstance(ts, (int, float)) and abs(time.time() - ts) <= rules.MAX_AGE_S:
            self.on_sled(payload)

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
        limit = self.rule.distance_ft
        if distance > limit:
            self._reach(run_id, FAR)
        elif distance < limit - BACK_FT:
            self._reach(run_id, START)

    def _reach(self, run_id, step):
        before, self.at = self.at, (run_id, step)
        # When this program has just started, the scene is up to the operator until the next step.
        if before is None or before in ((run_id, step), (run_id, UNKNOWN)):
            return
        scene = getattr(self.rule, STEPS[step])
        if not self.rule.on or not scene:
            return
        try:
            scenes.change(scene, MADE_BY)
        except scenes.Refused as e:
            logger.warning("Automatic scene %s: %s", scene, e)
        except redis_lib.RedisError:
            logger.exception("Automatic scene %s", scene)


def load():
    return SceneRule.objects.filter(pk=1).first() or SceneRule()


def report():
    rule = load()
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
